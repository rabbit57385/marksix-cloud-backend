"""Fixed-origin production Mark Six ResearchReader port for the first release."""
from hashlib import sha256
import json
import os
import re
import subprocess
from urllib.parse import urlsplit

from .projection import BadQuery, PREFIX, RID, parse_view, projection
from .release_contract import LIMIT, canonical, require, validate_manifest

ORIGIN = 'https://sbd-marksix-research-api.rabbit57385.workers.dev'
MANIFEST_SHA = 'afbf3323adfa1187a5ff8e9c14d7b4807d6b0be26d9c8758817e11406a94ef6a'
WINDOW = re.compile(rf'/research/releases/({RID})/(mainSix|withSpecial)_(100|300|1000)\.json')


def get(path, limit):
    # The approved Worker accepts curl TLS clients; Python urllib is blocked
    # by this edge configuration. No redirects or caller-supplied origins.
    result = subprocess.run(['curl','-q','--fail','--silent','--proto','=https',
                             '--max-time','8','--max-filesize',str(limit),ORIGIN+path],
                            capture_output=True,timeout=9,check=False)
    require(result.returncode == 0 and 0 < len(result.stdout) <= limit, 'research_upstream')
    return result.stdout


class WorkerResearchReader:
    def __init__(self, freshness):
        self.freshness = freshness

    @staticmethod
    def error(code, status):
        return code, canonical({'status':status,'source_revision':None,
                                'data':{'complete':False,'can_unlock':False}})

    def response(self, target):
        url = urlsplit(target)
        try:
            match = WINDOW.fullmatch(url.path)
            if url.path.startswith(PREFIX):
                view, params = parse_view(url.path,url.query)
            elif (url.path == '/research/manifest.json' or match) and not url.query:
                view, params = None, {}
            else:
                return self.error(404,'not_found')
            raw = get('/research/manifest.json',256*1024)
            require(sha256(raw).hexdigest() == MANIFEST_SHA,'unapproved_research_manifest')
            manifest = json.loads(raw)
            validate_manifest(manifest)
            if url.path == '/research/manifest.json':
                return 200, raw
            release = manifest['release_id']
            if params.get('release',release) != release or (match and match[1] != release):
                return self.error(404,'not_found')
            mode = match[2] if match else ('withSpecial' if params['include_special']=='true' else 'mainSix')
            periods = int(match[3] if match else params['window'])
            descriptor = next(f for f in manifest['files'] if f['mode']==mode and f['window']==periods)
            window = get('/research/'+descriptor['path'],LIMIT)
            require(len(window)==descriptor['bytes'] and sha256(window).hexdigest()==descriptor['sha256'],
                    'research_window_integrity')
            if match:
                return 200, window
            event = None
            if os.environ.get('MARKSIX_RESEARCH_UNLOCK_ENABLED') == '1':
                # The exact Manifest pin is authorized by the PC COMMIT/readback
                # handoff 345168 and MAC-03 verified formal object receipt.
                event = dict(committed=True,official_verified=True,sequence=manifest['source_backend_revision'],
                             cutoff=manifest['as_of_draw_no'],date=manifest['as_of_date'],
                             source_revision=manifest['source_revision'],source_sha256=manifest['source_sha256'])
            return 200, canonical(projection(view,params,manifest,json.loads(window),event,self.freshness()))
        except BadQuery:
            return self.error(400,'invalid_query')
        except LookupError as e:
            return self.error(404,'not_found') if type(e) is LookupError else self.error(503,'not_ready')
        except (ValueError,TypeError,StopIteration,OSError,subprocess.TimeoutExpired):
            return self.error(503,'not_ready')
