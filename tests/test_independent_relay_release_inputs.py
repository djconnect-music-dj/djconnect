"""No-network tests for the independent protected-main and Final readback."""
from copy import deepcopy
from unittest import TestCase

from scripts.verification import verify_independent_relay_release_inputs as subject


class IndependentRelayInputsTests(TestCase):
    def setUp(self):
        self.core, self.relay, self.tree = "a"*40, "b"*40, "c"*40
        self.calls = []
        self.root = f"/repos/{subject.RELAY}"
        self.final = self.root+"/actions/runs/400/attempts/2"
        self.responses = {}
        for repo, repo_id, sha in ((subject.CORE,subject.CORE_ID,self.core),(subject.RELAY,subject.RELAY_ID,self.relay)):
            self.responses[f"/repos/{repo}"] = {"id":repo_id,"full_name":repo,"default_branch":"main"}
            self.responses[f"/repos/{repo}/branches/main"] = {"protected":True,"name":"main","commit":{"sha":sha}}
        self.responses[self.root+f"/git/commits/{self.relay}"] = {"sha":self.relay,"tree":{"sha":self.tree}}
        self.responses[self.root+"/actions/workflows/post-merge-release-evidence.yml"] = {"id":37,"path":subject.FINAL_PATH}
        self.responses[self.final] = {"id":400,"run_attempt":2,"workflow_id":37,"head_sha":self.relay,
            "path":subject.FINAL_PATH,"head_branch":"main","event":"workflow_run","status":"completed",
            "conclusion":"success","head_repository":{"id":subject.RELAY_ID}}
        self.responses[self.final+"/jobs?per_page=30"] = {"total_count":1,"jobs":[{
            "name":subject.FINAL_JOB,"head_sha":self.relay,"run_id":400,"run_attempt":2,
            "status":"completed","conclusion":"success","steps":[{"name":step,"status":"completed","conclusion":"success"}
            for step in subject.FINAL_STEPS]}]}

    def run_check(self, receiver=None, **changes):
        def read(route):
            self.calls.append(route)
            return deepcopy(self.responses[route])
        return subject.verify(receiver or read,**(dict(core=self.core,relay=self.relay,tree=self.tree,final_id="400",
                    final_attempt="2")|changes))

    def test_exact_pins_pass_without_qualification_or_activation(self):
        result=self.run_check()
        self.assertEqual(result["relay_tree"],self.tree)
        self.assertFalse(result["runtime_qualified"])
        self.assertFalse(result["activation_allowed"])
        self.assertEqual(self.calls.count(self.root+"/branches/main"),2)

    def test_wrong_job_attempt_repo_and_tree_fail(self):
        for route,key,value in (
            (self.final,"run_attempt",1),(self.final,"head_repository",{"id":99}),
            (self.final+"/jobs?per_page=30","total_count",2),
            (self.root+f"/git/commits/{self.relay}","tree",{"sha":"d"*40})):
            with self.subTest(key=key):
                previous=self.responses[route][key]
                self.responses[route][key]=value
                with self.assertRaises(subject.Denied):
                    self.run_check()
                self.responses[route][key]=previous

    def test_final_job_missing_step_refuses(self):
        self.responses[self.final+"/jobs?per_page=30"]["jobs"][0]["steps"].pop()
        with self.assertRaisesRegex(subject.Denied,"job_unverified"):
            self.run_check()

    def test_main_moved_mid_run_refuses(self):
        def moving(route):
            self.calls.append(route)
            row=deepcopy(self.responses[route])
            if route==self.root+"/branches/main" and self.calls.count(route)==2:
                row["commit"]["sha"]="e"*40
            return row
        with self.assertRaisesRegex(subject.Denied,"current_protected_main"):
            self.run_check(moving)
