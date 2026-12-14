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
        cursor.execute("""SELECT owner, epoch, expires_at > clock_timestamp() AS live
                         FROM marksix.central_writer_lease WHERE singleton FOR SHARE""")
        state = cursor.fetchone()
        if not state or state['owner'] != self.owner or state['epoch'] != self.epoch or state['live'] is not True:
            raise WriterLeaseRejected()
        if bind:
            cursor.execute("SELECT set_config('marksix.writer_owner',%s,true), "
                           "set_config('marksix.writer_epoch',%s,true)",(self.owner,str(self.epoch)))
