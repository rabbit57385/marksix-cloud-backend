import json
from hashlib import sha256
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from marksix_cloud_backend.research_delivery import worker_reader as reader


class SuccessorReader(unittest.TestCase):
    def setUp(self):
        h='a'*64
        release='research-2-'+h[:24]
        self.window=b'{"isolated":true}'
        self.release=release
        self.manifest=dict(manifest_version='marksix-research-manifest-v1',game='marksix',
            release_id=release,scope='marksix_production',publication_status='published',complete=True,
            source_backend_revision=2,source_revision='marksix-source-v1:'+h, source_sha256=h,
            data_version='sha256:'+h,snapshot_sha256=h,input_sha256=h,calculation_contract='marksix-associations-v1',
            research_draw=dict(draw_no='28/123',draw_date='2028-06-07',numbers=[1,2,3,4,5,6],special_number=7),
            as_of_draw_no='28/123',as_of_date='2028-06-07',
            files=[dict(mode=m,window=w,path=f'releases/{release}/{m}_{w}.json',bytes=len(self.window),
                        sha256=sha256(self.window).hexdigest())
                   for m in ('mainSix','withSpecial') for w in (100,300,1000)])
        self.raw=json.dumps(self.manifest).encode()
        self.port=reader.WorkerResearchReader(lambda:{})
        self.path=f'/research/releases/{release}/mainSix_100.json'

    def test_successor_and_index_drift(self):
        with patch.object(reader,'get',side_effect=(self.raw,self.window,self.raw)):
            self.assertEqual(self.port.response(self.path),(200,self.window))
        with patch.object(reader,'get',side_effect=(self.raw,self.window,b'{}')):
            self.assertEqual(self.port.response(self.path)[0],503)

    def test_original_pin_and_worker_etag(self):
        manifest=json.loads(self.raw)
        manifest['source_backend_revision']=1
        manifest['release_id']=self.release.replace('research-2-','research-1-')
        for f in manifest['files']:
            f['path']=f['path'].replace(self.release,manifest['release_id'])
        with patch.object(reader,'get',return_value=json.dumps(manifest).encode()):
            self.assertEqual(self.port.response('/research/manifest.json')[0],503)
        headers=f'HTTP/2 200\r\netag: "sha256-{sha256(self.raw).hexdigest()}"\r\n\r\n'.encode()
        with patch.object(reader.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=headers+self.raw)):
            self.assertEqual(reader.get('/research/manifest.json',262144),self.raw)
        with patch.object(reader.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=headers+b'bad')):
            with self.assertRaisesRegex(ValueError,'worker_byte_identity'):
                reader.get('/research/manifest.json',262144)
