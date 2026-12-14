"""Mark Six role and epoch fence using PostgreSQL's clock."""
import re
from dataclasses import dataclass


class WriterLeaseRejected(Exception):
    pass


@dataclass(frozen=True)
class WriterLease:
    owner: str
    epoch: int

    @classmethod
    def parse(cls, owner, epoch):
        if owner not in ('mac','github') or not isinstance(epoch,str) or not re.fullmatch(r'[1-9][0-9]{0,17}',epoch):
            raise WriterLeaseRejected()
        return cls(owner, int(epoch))

    def require(self, cursor, *, bind=False):
        cursor.execute("SELECT owner,epoch,live FROM marksix.lock_central_writer_lease()")
        state = cursor.fetchone()
        if not state or state['owner'] != self.owner or state['epoch'] != self.epoch or state['live'] is not True:
            raise WriterLeaseRejected()
        if bind:
            cursor.execute("SELECT set_config('marksix.writer_owner',%s,true), "
                           "set_config('marksix.writer_epoch',%s,true)",(self.owner,str(self.epoch)))


def acquire(cursor, owner, expected_epoch, seconds):
    """Coordinator-only CAS. Commit this transaction before handing out the lease."""
    if owner not in ('mac','github') or type(expected_epoch) is not int or expected_epoch < 0:
        raise WriterLeaseRejected()
    if type(seconds) is not int or not 1 <= seconds <= 900:
        raise WriterLeaseRejected()
    cursor.execute("SELECT pg_try_advisory_xact_lock(786931651442194) AS acquired")
    if not cursor.fetchone()["acquired"]:
        raise WriterLeaseRejected()
    cursor.execute("SELECT 1 FROM marksix.managed_publish_intent WHERE NOT complete")
    if cursor.fetchone():
        raise WriterLeaseRejected()
    cursor.execute("""UPDATE marksix.central_writer_lease
                       SET owner=%s, epoch=epoch+1, expires_at=clock_timestamp()+make_interval(secs => %s)
                       WHERE singleton AND enforced AND epoch=%s AND expires_at<=clock_timestamp()
                       RETURNING epoch""", (owner,seconds,expected_epoch))
    row = cursor.fetchone()
    if not row:
        raise WriterLeaseRejected()
    return WriterLease(owner,row['epoch'])
