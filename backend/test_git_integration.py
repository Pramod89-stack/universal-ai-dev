"""Git publishing tests use isolated temporary repositories and no real account/network."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app import git_integration as git

class GitIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/'repo'; self.root.mkdir()
        self.git(['init','-b','v3-dev']); self.git(['config','user.name','Test User']); self.git(['config','user.email','test@example.invalid'])
        (self.root/'base.txt').write_text('base\n'); (self.root/'gone.txt').write_text('gone'); self.git(['add','base.txt','gone.txt']); self.git(['commit','-m','initial'])
        self.patcher=patch.object(git,'_repo',return_value=self.root); self.patcher.start(); self.addCleanup(self.patcher.stop)
        git.APPROVALS.clear(); git.STAGED_BY_UI.clear(); self.addCleanup(git.APPROVALS.clear); self.addCleanup(git.STAGED_BY_UI.clear)
        authpatch=patch.object(git.shutil,'which',return_value=None);authpatch.start();self.addCleanup(authpatch.stop)
    def tearDown(self): self.tmp.cleanup()
    def git(self,args): return subprocess.run(['git',*args],cwd=self.root,capture_output=True,check=True).stdout.decode()
    def test_remote_credentials_are_redacted_from_repository_info(self):
        self.git(['remote','add','origin','https://user:secret-token@github.com/example/repo.git'])
        info=git._ident(self.root)
        self.assertIn('[redacted]@github.com',info['remote']);self.assertNotIn('secret-token',repr(info))
    def test_repo_branch_status_and_untracked_diff(self):
        (self.root/'new.txt').write_text('one\ntwo\n')
        result=git.status();self.assertTrue(result['available']);self.assertEqual(result['branch'],'v3-dev')
        item=next(x for x in result['files'] if x['path']=='new.txt')
        self.assertEqual(item['status'],'untracked');self.assertIn('+one',item['diff']['text']);self.assertIn('+two',item['diff']['text'])
    def test_detects_staged_unstaged_and_deleted(self):
        (self.root/'base.txt').write_text('changed\n');self.git(['add','base.txt']);(self.root/'base.txt').write_text('later\n')
        self.git(['rm','gone.txt'])
        rows={x['path']:x for x in git._entries(self.root)}
        self.assertTrue(rows['base.txt']['staged']);self.assertTrue(rows['base.txt']['unstaged']);self.assertEqual(rows['gone.txt']['status'],'deleted')
    def test_secret_patterns_and_safe_placeholders(self):
        self.assertEqual(git.scan_text('API_KEY=your_api_key_here','x.py'),[])
        found=git.scan_text('password = superSecretValue_123\ngh_pat_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456','x.env')
        self.assertEqual([x['line'] for x in found],[1,2]);self.assertNotIn('superSecretValue',repr(found))
        self.assertTrue(any(x['type']=='private key' for x in git.scan_text('-----BEGIN PRIVATE KEY-----')))
        self.assertTrue(any(x['type']=='credential assignment' for x in git.scan_text('AWS_SECRET_ACCESS_KEY=Value_123456')))
        self.assertTrue(any(x['type']=='credential assignment' for x in git.scan_text('token=TokenValue_123456')))
        self.assertTrue(any(x['type']=='database URL' for x in git.scan_text('postgres://user:secret@host/db')))
    def test_stage_only_selected_path_and_preserves_unrelated_staged_work(self):
        (self.root/'unrelated.txt').write_text('old');self.git(['add','unrelated.txt']);self.git(['commit','-m','base unrelated'])
        (self.root/'unrelated.txt').write_text('user staged');self.git(['add','unrelated.txt'])
        (self.root/'chosen.txt').write_text('chosen')
        git.stage(['chosen.txt'])
        cached=self.git(['diff','--cached','--name-only']).splitlines()
        self.assertEqual(set(cached),{'chosen.txt','unrelated.txt'})
        self.assertEqual(git.STAGED_BY_UI[str(self.root)],{'chosen.txt'})
    def test_dashboard_rename_preview_commit_and_unstage_cover_both_paths(self):
        source=self.root/'gone.txt';target=self.root/'renamed.txt';source.rename(target)
        git.stage(['gone.txt','renamed.txt'])
        staged=next(x for x in git._entries(self.root) if x['path']=='renamed.txt')
        self.assertEqual(staged['status'],'renamed');self.assertTrue(staged['dashboard_staged'])
        with patch.object(git,'validate',return_value={'passed':True,'checks':[]}):preview=git.commit_preview(['renamed.txt'],'rename file')
        self.assertIn('rename from gone.txt',preview['diff'])
        with patch.object(git,'validate',return_value={'passed':True,'checks':[]}):git.commit(preview['approval'],True)
        self.assertTrue(any(row.startswith('R') for row in self.git(['show','--name-status','--pretty=','HEAD']).splitlines()))
    def test_preexisting_staged_file_is_never_adopted(self):
        (self.root/'old.txt').write_text('staged');self.git(['add','old.txt'])
        with self.assertRaisesRegex(git.GitError,'staged user changes'):git.stage(['old.txt'])
        self.assertEqual(git.STAGED_BY_UI.get(str(self.root),set()),set())
    def test_status_redacts_secret_values_and_staged_scanner_finds_line(self):
        secret='ghp_'+'B'*30;(self.root/'visible.txt').write_text('token='+secret+'\n')
        status=git.status();self.assertNotIn(secret,repr(status));self.assertIn('[REDACTED',status['files'][0]['diff']['text'])
        self.git(['add','visible.txt'])
        found=git._scan_staged(self.root);self.assertEqual(found[0]['file'],'visible.txt');self.assertNotIn(secret,repr(found))
    def test_unstage_does_not_touch_existing_staged_user_file(self):
        (self.root/'user.txt').write_text('user staged');self.git(['add','user.txt'])
        with self.assertRaisesRegex(git.GitError,'protected'):git.unstage(['user.txt'])
        self.assertIn('user.txt',self.git(['diff','--cached','--name-only']))
    def test_secret_blocks_stage_and_commit_preview_without_echoing_value(self):
        secret='ghp_'+'A'*30;(self.root/'leak.txt').write_text('token='+secret)
        with self.assertRaises(git.GitError) as caught:git.stage(['leak.txt'])
        self.assertIn('leak.txt:1',str(caught.exception));self.assertNotIn(secret,str(caught.exception))
    def test_main_branch_is_blocked_for_mutations(self):
        self.git(['checkout','-b','main'])
        (self.root/'new').write_text('x')
        with self.assertRaisesRegex(git.GitError,'restricted to v3-dev'):git.stage(['new'])
    def test_commit_requires_review_and_never_commits_unrelated_staged_files(self):
        (self.root/'selected.txt').write_text('reviewed');(self.root/'other.txt').write_text('unrelated');self.git(['add','other.txt'])
        git.stage(['selected.txt'])
        checks={'passed':True,'checks':[]}
        with patch.object(git,'validate',return_value=checks): preview=git.commit_preview(['selected.txt'],'selected only')
        with patch.object(git,'validate',return_value=checks):
            with self.assertRaisesRegex(git.GitError,'Explicit commit review'):git.commit(preview['approval'],False)
            result=git.commit(preview['approval'],True)
        self.assertEqual(result['branch'],'v3-dev')
        committed=self.git(['show','--pretty=','--name-only','HEAD']).splitlines()
        self.assertEqual(committed,['selected.txt'])
        self.assertIn('other.txt',self.git(['diff','--cached','--name-only']))
        with self.assertRaises(git.GitError):git.commit(preview['approval'],True)
    def test_commit_approval_expires_and_is_bound_to_reviewed_diff(self):
        (self.root/'a').write_text('one');git.stage(['a'])
        with patch.object(git,'validate',return_value={'passed':True,'checks':[]}):p=git.commit_preview(['a'],'message')
        (self.root/'a').write_text('changed after preview')
        with self.assertRaisesRegex(git.GitError,'approval required'):git.commit(p['approval'],True)
    def test_failed_validation_blocks_commit_approval(self):
        (self.root/'a').write_text('content');git.stage(['a'])
        with patch.object(git,'validate',return_value={'passed':False,'checks':[{'name':'Backend tests','passed':False}]}):p=git.commit_preview(['a'],'message')
        self.assertFalse(p['can_approve']);self.assertIsNone(p['approval'])
    def test_approval_expiration_and_approval_types_are_separate(self):
        token=git._approval('commit','digest')
        with patch.object(git.time,'monotonic',return_value=git.APPROVALS[token]['time']+git.TTL+1):
            with self.assertRaisesRegex(git.GitError,'approval required'):git._consume(token,'commit','digest')
        (self.root/'a').write_text('content');git.stage(['a'])
        with patch.object(git,'validate',return_value={'passed':True,'checks':[]}):preview=git.commit_preview(['a'],'local only')
        with self.assertRaisesRegex(git.GitError,'push approval'):git.push(preview['approval'],True)
    def test_remote_divergence_detected_with_isolated_bare_repository(self):
        bare=Path(self.tmp.name)/'remote.git'
        subprocess.run(['git','clone','--bare',str(self.root),str(bare)],capture_output=True,check=True)
        self.git(['remote','add','origin',str(bare)])
        clone=Path(self.tmp.name)/'clone';subprocess.run(['git','clone','--branch','v3-dev',str(bare),str(clone)],capture_output=True,check=True)
        subprocess.run(['git','config','user.name','Other'],cwd=clone,check=True);subprocess.run(['git','config','user.email','other@example.invalid'],cwd=clone,check=True)
        (clone/'remote.txt').write_text('remote commit');subprocess.run(['git','add','remote.txt'],cwd=clone,check=True);subprocess.run(['git','commit','-m','remote'],cwd=clone,check=True)
        fetched=subprocess.run(['git',f'--git-dir={bare}','fetch',str(clone),'refs/heads/v3-dev'],capture_output=True,check=True)
        remote_head=subprocess.run(['git',f'--git-dir={bare}','rev-parse','FETCH_HEAD'],capture_output=True,check=True).stdout.decode().strip()
        subprocess.run(['git',f'--git-dir={bare}','update-ref','refs/heads/v3-dev',remote_head],check=True)
        (self.root/'local.txt').write_text('local commit');self.git(['add','local.txt']);self.git(['commit','-m','local'])
        state=git._remote(self.root,git._ident(self.root));self.assertTrue(state['diverged']);self.assertGreater(state['incoming'],0);self.assertGreater(state['outgoing'],0)
    def test_gh_auth_status_uses_cli_and_returns_no_credentials(self):
        with patch.object(git.shutil,'which',return_value='/usr/bin/gh'),patch.object(git.subprocess,'run',return_value=type('R',(),{'returncode':0})()) as run:
            result=git._gh()
        self.assertTrue(result['authenticated']);self.assertNotIn('token',repr(result).lower());self.assertEqual(run.call_args.args[0],['/usr/bin/gh','auth','status'])
    def test_repository_list_uses_authenticated_gh_json_without_credentials(self):
        payload=b'[{"nameWithOwner":"owner/repo","isPrivate":true,"url":"https://github.com/owner/repo"}]'
        with patch.object(git.shutil,'which',return_value='/usr/bin/gh'), \
             patch.object(git,'_gh',return_value={'authenticated':True,'message':'GitHub CLI is authenticated.'}), \
             patch.object(git.subprocess,'run',return_value=subprocess.CompletedProcess([],0,payload,b'')) as run:
            result=git.repositories()
        self.assertTrue(result['available'])
        self.assertEqual(result['repositories'],[{'name':'owner/repo','private':True,'url':'https://github.com/owner/repo'}])
        self.assertEqual(run.call_args.args[0],['/usr/bin/gh','repo','list','--limit','100','--json','nameWithOwner,isPrivate,url'])
        self.assertNotIn('token',repr(result).lower())
    def test_repository_list_fails_closed_for_missing_auth_or_invalid_output(self):
        with patch.object(git.shutil,'which',return_value=None):
            self.assertFalse(git.repositories()['available'])
        with patch.object(git.shutil,'which',return_value='/usr/bin/gh'), \
             patch.object(git,'_gh',return_value={'authenticated':False,'message':'Not authenticated.'}), \
             patch.object(git.subprocess,'run') as run:
            self.assertFalse(git.repositories()['available']);run.assert_not_called()
        with patch.object(git.shutil,'which',return_value='/usr/bin/gh'), \
             patch.object(git,'_gh',return_value={'authenticated':True}), \
             patch.object(git.subprocess,'run',return_value=subprocess.CompletedProcess([],1,b'',b'private-token-value')):
            result=git.repositories()
        self.assertFalse(result['available']);self.assertNotIn('private-token-value',repr(result))
    def test_missing_push_approval_and_auth_failure(self):
        with self.assertRaisesRegex(git.GitError,'push approval'):git.push('missing',True)
        with patch.object(git,'_gh',return_value={'authenticated':False,'message':'not logged in'}):
            with self.assertRaisesRegex(git.GitError,'not logged in'):git.push_preview()
    def test_push_uses_separate_approval_and_has_no_force_flag(self):
        base=git._ident(self.root)['head'];(self.root/'local.txt').write_text('outgoing');self.git(['add','local.txt']);self.git(['commit','-m','outgoing'])
        remote={'remote_head':base,'outgoing':1,'incoming':0,'diverged':False}
        with patch.object(git,'_gh',return_value={'authenticated':True}),patch.object(git,'_remote',return_value=remote):preview=git.push_preview()
        self.assertEqual(preview['target_branch'],'v3-dev')
        calls=[];original=git._run
        def capture(args,cwd,**kwargs):
            calls.append(args)
            if args[:2]==['git','push']:return subprocess.CompletedProcess(args,0,b'',b'')
            return original(args,cwd,**kwargs)
        with patch.object(git,'_remote',return_value=remote),patch.object(git,'_run',side_effect=capture):
            result=git.push(preview['approval'],True)
        pushargs=next(args for args in calls if args[:2]==['git','push'])
        self.assertNotIn('--force',pushargs);self.assertTrue(result['pushed']);self.assertEqual(result['target_branch'],'v3-dev')

    def _make_outgoing(self, content='ordinary change\n'):
        base=git._ident(self.root)['head']
        (self.root/'outgoing.txt').write_text(content)
        self.git(['add','outgoing.txt']);self.git(['commit','-m','outgoing'])
        return base
    def _push_preview(self, base):
        state={'remote_head':base,'outgoing':1,'incoming':0,'diverged':False}
        with patch.object(git,'_gh',return_value={'authenticated':True}),patch.object(git,'_remote',return_value=state):
            return git.push_preview()
    def test_push_preview_scans_outgoing_commits_even_when_committed_outside_dashboard(self):
        secret='ghp_'+'Z'*30;base=self._make_outgoing('token='+secret+'\n')
        with patch.object(git,'_gh',return_value={'authenticated':True}),patch.object(git,'_remote',return_value={'remote_head':base,'outgoing':1,'incoming':0,'diverged':False}):
            with self.assertRaises(git.GitError) as caught:git.push_preview()
        self.assertIn('outgoing.txt:1',str(caught.exception));self.assertNotIn(secret,str(caught.exception))
    def test_secret_in_outgoing_commit_message_is_blocked_and_redacted(self):
        base=git._ident(self.root)['head'];secret='ghp_'+'M'*30
        (self.root/'plain.txt').write_text('safe')
        self.git(['add','plain.txt']);self.git(['commit','-m','token='+secret])
        with patch.object(git,'_gh',return_value={'authenticated':True}),patch.object(git,'_remote',return_value={'remote_head':base,'outgoing':1,'incoming':0,'diverged':False}):
            with self.assertRaises(git.GitError) as caught:git.push_preview()
        self.assertNotIn(secret,str(caught.exception));self.assertIn('commit',str(caught.exception))

    def test_secret_added_after_push_preview_is_rejected_on_push(self):
        base=self._make_outgoing();preview=self._push_preview(base)
        secret='ghp_'+'Q'*30;(self.root/'later.txt').write_text('token='+secret);self.git(['add','later.txt']);self.git(['commit','-m','outside dashboard'])
        with patch.object(git,'_remote',return_value={'remote_head':base,'outgoing':2,'incoming':0,'diverged':False}):
            with self.assertRaisesRegex(git.GitError,'Commit changed'):git.push(preview['approval'],True)
        self.assertNotIn(secret,repr(git.status()))
    def test_push_approval_rejects_changed_remote_head(self):
        base=self._make_outgoing();preview=self._push_preview(base)
        state={'remote_head':'f'*40,'outgoing':1,'incoming':0,'diverged':False}
        with patch.object(git,'_remote',return_value=state):
            with self.assertRaisesRegex(git.GitError,'Remote changed'):git.push(preview['approval'],True)
    def test_push_approval_cannot_be_used_after_active_repository_changes(self):
        token=git._approval('push','digest',repo=str(self.root),identity={},state={},commits=[])
        other=Path(self.tmp.name)/'other';other.mkdir()
        with patch.object(git,'_repo',return_value=other):
            with self.assertRaisesRegex(git.GitError,'Active repository changed'):git.push(token,True)

    def test_push_approval_expires_and_is_single_use(self):
        base=self._make_outgoing();preview=self._push_preview(base);item=git.APPROVALS[preview['approval']]
        with patch.object(git.time,'monotonic',return_value=item['time']+git.TTL+1),patch.object(git,'_remote',return_value={'remote_head':base,'outgoing':1,'incoming':0,'diverged':False}):
            with self.assertRaisesRegex(git.GitError,'approval required'):git.push(preview['approval'],True)
        with patch.object(git,'_remote',return_value={'remote_head':base,'outgoing':1,'incoming':0,'diverged':False}),patch.object(git,'_run') as run:
            with self.assertRaisesRegex(git.GitError,'approval required'):git.push(preview['approval'],True)
            run.assert_not_called()
    def test_commit_preserves_unrelated_unstaged_and_staged_user_changes_and_cleans_index(self):
        (self.root/'selected.txt').write_text('selected');git.stage(['selected.txt'])
        (self.root/'staged-user.txt').write_text('staged user');self.git(['add','staged-user.txt'])
        (self.root/'unstaged-user.txt').write_text('unstaged user')
        with patch.object(git,'validate',return_value={'passed':True,'checks':[]}):preview=git.commit_preview(['selected.txt'],'selected')
        with patch.object(git,'validate',return_value={'passed':True,'checks':[]}):git.commit(preview['approval'],True)
        self.assertEqual(self.git(['show','--pretty=','--name-only','HEAD']).splitlines(),['selected.txt'])
        self.assertEqual(set(self.git(['diff','--cached','--name-only']).splitlines()),{'staged-user.txt'})
        self.assertIn('?? unstaged-user.txt',self.git(['status','--porcelain']))
        self.assertEqual((self.root/'unstaged-user.txt').read_text(),'unstaged user')

    def test_git_mutation_routes_reject_untrusted_origins(self):
        from app.api import git as api
        from fastapi import HTTPException
        request=type('Request',(),{'headers':{'origin':'https://attacker.invalid'}})()
        with self.assertRaises(HTTPException) as caught:api.push_preview(request)
        self.assertEqual(caught.exception.status_code,403)
    def test_private_key_contents_are_redacted_as_a_block(self):
        value='-----BEGIN PRIVATE KEY-----\nMIIEsecretmaterial123456\n-----END PRIVATE KEY-----\n'
        redacted=git._redact_diff(value)
        self.assertNotIn('MIIEsecretmaterial123456',redacted)
        self.assertIn('private key material',redacted)

    def test_backend_routes_require_explicit_commit_and_push_reviews(self):
        from app.api import git as api
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):api.commit(api.ApprovalInput(approval='a'*32,reviewed=False),type('Request',(),{'headers':{'origin':'http://localhost:5173'}})())
        with self.assertRaises(HTTPException):api.push(api.ApprovalInput(approval='a'*32,reviewed=False),type('Request',(),{'headers':{'origin':'http://localhost:5173'}})())

if __name__=='__main__':unittest.main()
