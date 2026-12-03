import json, os, tempfile, time, unittest, sqlite3
from pathlib import Path
from unittest.mock import patch
from app import vercel_integration as v, database

class VercelTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name); self.dbpath=self.root/'history.sqlite3'; self.dbpatch=patch.object(database,'DB_PATH',self.dbpath); self.dbpatch.start(); self.addCleanup(self.dbpatch.stop); database.initialize(); (self.root/'frontend').mkdir(); (self.root/'frontend'/'package.json').write_text('{"scripts":{"build":"vite build"}}'); (self.root/'frontend'/'vite.config.ts').write_text('export default {}'); (self.root/'frontend'/'src').mkdir(); (self.root/'frontend'/'src'/'main.ts').write_text('export default 1'); self.linkdir=self.root/'frontend'/'.vercel'; self.linkdir.mkdir(); (self.linkdir/'project.json').write_text('{"projectId":"project123","orgId":"team123","projectName":"sample"}')
  self.project={'project_id':'project123','team_id':'team123','project_name':'sample'}
  self.active=patch.object(v,'_project',return_value=self.root); self.active.start(); self.addCleanup(self.active.stop)
  self.cli=patch.object(v,'_cli',return_value='/fake/vercel'); self.cli.start(); self.addCleanup(self.cli.stop)
  self.original_run=v._run; self.run=patch.object(v,'_run',side_effect=self.fake_run); self.mock_run=self.run.start(); self.addCleanup(self.run.stop)
  v.APPROVALS.clear();v.DEPLOYMENTS.clear()
 def tearDown(self): self.temp.cleanup()
 def fake_run(self,args,cwd,timeout=30):
  if args==['--version']:return 0,'Vercel CLI 40.0.0'
  if args==['whoami']:return 0,'demo-user'
  if args[0]=='deploy':return 0,'https://sample-preview.vercel.app\nDeployment ID: dpl_123456789'
  if args[0]=='inspect':
   item=v.DEPLOYMENTS.get(args[1],{});return 0,json.dumps({'readyState':'READY','id':item.get('id'),'createdAt':123,'projectId':'project123','target':'preview','meta':{'githubCommitSha':item.get('source_revision')}})
  if args[0]=='logs':return 0,'log line'
  return 0,'ok'
 def preflight(self):
  return patch.object(v.subprocess,'run',side_effect=lambda args,**kw:(type('P',(),{'returncode':0,'stdout':'a'*40,'stderr':''})() if args[0]=='git' else type('P',(),{'returncode':0,'stdout':'build ok','stderr':''})()))
 def test_missing_cli_and_unauthenticated_and_unlinked(self):
  with patch.object(v,'_cli',return_value=None):self.assertFalse(v.status()['available'])
  with patch.object(v,'_run',side_effect=[(0,'v40'),(1,'')]):self.assertFalse(v.status()['authenticated'])
  (self.linkdir/'project.json').unlink();self.assertFalse(v.status()['linked'])

 def test_repository_level_link_still_uses_fixed_frontend_upload_root(self):
  (self.linkdir/'project.json').unlink(); rootlink=self.root/'.vercel'; rootlink.mkdir(); (rootlink/'project.json').write_text('{"projectId":"project123","orgId":"team123","projectName":"sample"}')
  scanned=v._scan(self.root)
  self.assertEqual(scanned['deployment_directory'],'frontend')
  self.assertEqual(v._link(self.root)[0],self.root/'frontend')

 def test_secret_detection_and_environment_exclusion(self):
  (self.root/'frontend'/'src'/'bad.ts').write_text('const api_key = "abcdefghijklmnop1234"')
  (self.root/'frontend'/'.env.production').write_text('TOKEN=private')
  p=v._scan(self.root);self.assertTrue(p['secret_findings']);self.assertTrue(any(x['path'].endswith('.env.production') for x in p['excluded']));self.assertFalse(any(x['path'].endswith('.env.production') for x in p['included']))
 def test_unsafe_symlink_excluded_and_arbitrary_deploy_path_impossible(self):
  outside=self.root.parent/'outside-secret';outside.write_text('safe')
  try:(self.root/'frontend'/'escape').symlink_to(outside)
  except OSError:self.skipTest('symlinks unavailable')
  p=v._scan(self.root);self.assertTrue(any(x['path'].endswith('/escape') for x in p['excluded']))
  with patch.object(v,'_consume',return_value={'source':'x','project':self.project,'directory':'../../tmp'}):
   with self.assertRaises(v.VercelError):v.deploy_preview('a'*32,True)
 def test_failed_preflight_and_expired_reused_stale_approval(self):
  with patch.object(v.subprocess,'run',return_value=type('P',(),{'returncode':1,'stdout':'fail','stderr':''})()):
   self.assertFalse(v.preflight()['can_deploy'])
  with self.preflight():
   p=v.preview_review(); token=p['approval'];v.APPROVALS[token]['time']=time.monotonic()-v.TTL-1
   with self.assertRaises(v.VercelError):v._consume(token,'preview')
   p=v.preview_review();v.APPROVALS[p['approval']]['target']='production'
   with self.assertRaises(v.VercelError):v._consume(p['approval'],'preview')
   p=v.preview_review();v._consume(p['approval'],'preview')
   with self.assertRaises(v.VercelError):v._consume(p['approval'],'preview')
   p=v.preview_review();(self.root/'frontend'/'src'/'main.ts').write_text('changed')
   with self.assertRaises(v.VercelError):v._consume(p['approval'],'preview')
 def test_preview_deploy_then_verified_preview_required_for_production(self):
  with self.preflight():
   p=v.preview_review()
   with self.assertRaises(v.VercelError):v.production_review('https://unknown.vercel.app')
   result=v.deploy_preview(p['approval'],True);self.assertEqual(result['environment'],'preview')
   with self.assertRaises(v.VercelError):v.production_review(result['url'])
   v.verify_preview(result['url'])
   prod=v.production_review(result['url']);self.assertEqual(prod['target'],'production')
   v.deploy_production(prod['approval'],True)
  self.assertTrue(any('--prod' in str(c.args[0]) for c in self.mock_run.call_args_list))
 def test_wrong_project_or_target_and_credential_redaction_and_failures(self):
  self.assertNotIn('verysecret',v._redact('VERCEL_TOKEN=verysecret'))
  self.assertNotIn('shortsecretvalue',v._redact('Bearer shortsecretvalue'))
  self.assertNotIn('private-material',v._redact('-----BEGIN RSA PRIVATE KEY-----\nprivate-material\n-----END RSA PRIVATE KEY-----'))
  self.assertNotIn('x',v._redact('Bearer x'))
  self.assertNotIn('tiny',v._redact('authorization: Bearer tiny'))
  self.assertNotIn('message-secret',v._redact('Error: failed token=message-secret'))
  self.assertNotIn('multi-secret',v._redact('-----BEGIN OPENSSH PRIVATE KEY-----\nmulti-secret\n-----END OPENSSH PRIVATE KEY-----'))
  (self.root/'frontend'/'src'/'main.ts').write_text('changed')
  with self.preflight():p=v.preview_review()
  (self.linkdir/'project.json').write_text('{"projectId":"different","orgId":"team123"}')
  with self.assertRaises(v.VercelError):v._consume(p['approval'],'preview')
  (self.linkdir/'project.json').write_text('{"projectId":"project123","orgId":"team123"}')
  with self.preflight():
   p=v.preview_review()
   self.mock_run.side_effect=lambda args,cwd,timeout=30:(1,'failed token=not-a-real-secret') if args[0]=='deploy' else self.fake_run(args,cwd,timeout)
   with self.assertRaises(v.VercelError):v.deploy_preview(p['approval'],True)
  with patch.object(v.subprocess,'run',side_effect=__import__('subprocess').TimeoutExpired(['vercel'],10)):
   with self.assertRaises(v.VercelError):self.original_run(['inspect','url'],self.root,timeout=1)

 def test_persistent_history_and_inspection_failure_preserves_status(self):
  project=self.project; item={'id':'dpl_history1','environment':'preview','target':'preview','url':'https://history.vercel.app','status':'ready','created_at':10.0,'updated_at':10.0,'project':project,'source':'digest','source_revision':'a'*40,'verified':False}
  v._save_deployment(item); v.DEPLOYMENTS.clear(); self.assertEqual(v.deployment_history()[0]['id'],'dpl_history1')
  v.DEPLOYMENTS[item['url']]=item
  with patch.object(v,'_run',return_value=(1,'inspect token=shortsecret')):
   got=v.deployment_status(item['url'])
  self.assertEqual(got['status'],'ready'); self.assertNotIn('shortsecret',got['inspection_error']) # inspection diagnostics are redacted
  v.DEPLOYMENTS.clear(); self.assertEqual(v.deployment_history()[0]['status'],'ready')

 def test_ready_wrong_source_or_project_is_not_verified(self):
  with self.preflight():
   review=v.preview_review(); deployed=v.deploy_preview(review['approval'],True)
   self.mock_run.side_effect=lambda args,cwd,timeout=30:(0,json.dumps({'readyState':'READY','id':deployed['id'],'projectId':'some-other-project','target':'preview','meta':{'githubCommitSha':'b'*40}})) if args[0]=='inspect' else self.fake_run(args,cwd,timeout)
   with self.assertRaises(v.VercelError):v.verify_preview(deployed['url'])
   self.assertFalse(v.DEPLOYMENTS[deployed['url']].get('verified'))

 def test_approval_invalidated_by_vercel_metadata_and_path_traversal(self):
  with self.preflight():
   item=v.preview_review(); (self.root/'frontend'/'vercel.json').write_text('{"cleanUrls":true}')
   with self.assertRaises(v.VercelError):v._consume(item['approval'],'preview')
  with self.assertRaises(v.VercelError):v._checked_directory({'directory':'../frontend'},self.root)



 def test_preview_id_mismatch_and_failed_reinspection_never_verify(self):
  with self.preflight():
   review=v.preview_review(); deployed=v.deploy_preview(review['approval'],True)
   self.mock_run.side_effect=lambda args,cwd,timeout=30:(0,json.dumps({'readyState':'READY','id':'dpl_wrongid','projectId':'project123','target':'preview','meta':{'githubCommitSha':deployed['source_revision']}})) if args[0]=='inspect' else self.fake_run(args,cwd,timeout)
   with self.assertRaises(v.VercelError):v.verify_preview(deployed['url'])
   self.assertNotEqual(v.DEPLOYMENTS[deployed['url']].get('remote_id'),v.DEPLOYMENTS[deployed['url']]['id'])
   self.mock_run.side_effect=lambda args,cwd,timeout=30:(1,'inspection token=short') if args[0]=='inspect' else self.fake_run(args,cwd,timeout)
   with self.assertRaises(v.VercelError):v.verify_preview(deployed['url'])
   self.assertFalse(v.DEPLOYMENTS[deployed['url']].get('verified'))

 def test_stale_production_approval_rejects_changed_preview(self):
  with self.preflight():
   reviewed=v.preview_review(); deployed=v.deploy_preview(reviewed['approval'],True); v.verify_preview(deployed['url']); approval=v.production_review(deployed['url'])
   v.DEPLOYMENTS[deployed['url']]['source']='changed-digest'
   with self.assertRaises(v.VercelError):v.deploy_production(approval['approval'],True)

 def test_no_automatic_deployment_on_git_push(self):
  # The integration exposes upload only behind its explicit approval routes.
  self.assertFalse(any('vercel' in line.lower() for line in Path(__file__).with_name('app').joinpath('git_integration.py').read_text().splitlines()))

if __name__=='__main__':unittest.main()
