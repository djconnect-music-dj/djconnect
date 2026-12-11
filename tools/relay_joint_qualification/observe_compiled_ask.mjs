// Independent Core diagnostic; does not emit a joint qualification artifact.
import assert from "node:assert/strict";
import {createHash, generateKeyPairSync, randomBytes} from "node:crypto";
import {execFileSync} from "node:child_process";
import {mkdtemp, readFile, readdir, realpath, rm} from "node:fs/promises";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {dirname, isAbsolute, join, resolve} from "node:path";
import {fileURLToPath} from "node:url";

const [relayInput, expectedSource, expectedTree, extra]=process.argv.slice(2);
assert(isAbsolute(relayInput)&&/^[a-f0-9]{40}$/.test(expectedSource)&&/^[a-f0-9]{40}$/.test(expectedTree)&&!extra);
const core=resolve(dirname(fileURLToPath(import.meta.url)),"../..");
const relay=await realpath(relayInput), sha=bytes=>createHash("sha256").update(bytes).digest("hex");
const git=(cwd,...args)=>execFileSync("git",args,{cwd,encoding:"ascii",timeout:10000,
 env:{...Object.fromEntries(Object.entries(process.env).filter(([key])=>!key.startsWith("GIT_"))),
 GIT_NO_REPLACE_OBJECTS:"1",GIT_NO_LAZY_FETCH:"1",GIT_TERMINAL_PROMPT:"0"}}).trim();
const coreSha=git(core,"rev-parse","HEAD");
assert.equal(git(core,"status","--porcelain","--untracked-files=normal"),"");
const checkRelay=()=>{
 assert.equal(git(relay,"rev-parse","HEAD"),expectedSource);
 assert.equal(git(relay,"rev-parse","HEAD^{tree}"),expectedTree);
 assert.equal(git(relay,"status","--porcelain","--untracked-files=normal"),"");
};
checkRelay();
const opt={env:{PATH:process.env.PATH,PYTHONPATH:core,PYTHONDONTWRITEBYTECODE:"1"},
 cwd:core,encoding:"utf8",timeout:10000,maxBuffer:16384};
const frames=JSON.parse(execFileSync(process.env.DJC_CORE_TEST_PYTHON??"python3",
 [join(core,"tools/relay_joint_qualification/capture_ask.py")],opt));
assert.equal(frames.length,2);
assert.equal(new Set(frames.map(f=>f.ha_user_hash)).size,2);
assert.equal(new Set(frames.map(f=>f.ha_install_id)).size,2);
assert.equal(frames[0].target_device_id,frames[1].target_device_id);
const scratch=await mkdtemp(join(await realpath(tmpdir()),"core-relay-ask."));
try {
 const modules=join(scratch,"modules"), lock=await readFile(join(relay,"package-lock.json"));
 execFileSync(process.execPath,[join(relay,"deployment/watch-lifecycle/compile-integrated-closed.mjs"),relay,expectedSource,modules],
  {cwd:relay,env:{PATH:process.env.PATH},timeout:60000});
 const measured=JSON.parse(await readFile(join(modules,"local-compile-measurement.json"),"utf8"));
 assert.equal(measured.kind,"untrusted_local_fresh_compile_measurement_v1");
 assert.equal(measured.source_sha,expectedSource);
 assert.equal(measured.package_lock_sha256,sha(lock));
 const moduleNames=["relay-api.mjs","watch-machine-authority.mjs","watch-machine-broker.mjs","watch-machine-edge.mjs"];
 assert.deepEqual(Object.keys(measured.module_sha256).sort(),moduleNames);
 for(const name of moduleNames)assert.equal(sha(await readFile(join(modules,name))),measured.module_sha256[name]);
 const main="relay-api.mjs", bytes=await readFile(join(modules,main)), contents=bytes.toString("utf8");
 assert.deepEqual(Buffer.from(contents),bytes);
 const require=createRequire(join(relay,"package.json")), wrangler=require("wrangler");
 const wranglerRequire=createRequire(require.resolve("wrangler"));
 assert.equal(wranglerRequire("miniflare/package.json").version,
  JSON.parse(lock).packages["node_modules/wrangler/node_modules/miniflare"].version);
 const {Miniflare,convertV4MiniflareOptions,Log,LogLevel}=wranglerRequire("miniflare");
 const tokens=["fixture-ask-target-a","fixture-ask-target-b"];
 const relaySecret=randomBytes(32).toString("base64url"), apnsKey=generateKeyPairSync("ec",{namedCurve:"prime256v1",
  privateKeyEncoding:{type:"pkcs8",format:"pem"},publicKeyEncoding:{type:"spki",format:"pem"}}).privateKey;
 const intercepts=[], unexpected=[];
 const runtime=new Miniflare({...convertV4MiniflareOptions({workers:[{
  name:"compiled-relay",modulesRoot:modules,modules:[{type:"ESModule",path:join(modules,main),contents}],
  compatibilityDate:"2026-06-20",compatibilityFlags:["nodejs_compat"],d1Databases:{DB:"isolated-fixture-db"},
  bindings:{DJCONNECT_RELAY_SECRET:relaySecret,APNS_TEAM_ID:"FIXTURETEAM",APNS_KEY_ID:"FIXTUREKEY",
   APNS_PRIVATE_KEY:apnsKey,APNS_TOKEN_ENCRYPTION_KEY:randomBytes(32).toString("base64"),
   APNS_TOPIC_IOS:"dev.djconnect.ios",APNS_TOPIC_MACOS:"dev.djconnect.mac",APNS_TOPIC_WATCHOS:"dev.djconnect.ios.watch",
   APNS_ENVIRONMENT:"sandbox", DJCONNECT_SMOKE_TEST_MODE:"disabled",ORDINARY_ALERT_CONSENT_ENABLED:"0",
   ORDINARY_ASK_DJ_ENABLED:"0",ORDINARY_ASK_DJ_LEGACY_FENCE_ENABLED:"0",ORDINARY_MOMENTS_ENABLED:"0"},
  outboundService:async request=>{
   const index=tokens.findIndex(token=>request.url==="https://api.sandbox.push.apple.com/3/device/"+token);
   if(index===-1||request.method!=="POST"){unexpected.push(true);return new Response(null,{status:503});}
   intercepts.push({index,topic:request.headers.get("apns-topic"),expiration:request.headers.get("apns-expiration"),
    body:await request.json()});
   return new Response("{}",{status:200});
  },
 }],d1Persist:false,log:new Log(LogLevel.NONE)}),host:"127.0.0.1",port:0,enableDevRegistry:false});
 try {
  assert.equal((await runtime.ready).hostname,"127.0.0.1");
  const db=await runtime.getD1Database("DB","compiled-relay"), worker=await runtime.getWorker("compiled-relay");
  const migrationPath=join(relay,"migrations");
  for(const name of (await readdir(migrationPath)).filter(n=>/^\d{4}_.+\.sql$/.test(n)).sort()){
   const statements=wrangler.unstable_splitSqlQuery(await readFile(join(migrationPath,name),"utf8"));
   for(const sql of statements)await db.prepare(sql).run();
  }
  const post=(path,input,auth)=>worker.fetch("https://relay-fixture.invalid"+path,{method:"POST",
   headers:{"content-type":"application/json",...(auth?{authorization:"Bearer "+auth}:{})},body:JSON.stringify(input)});
  const auth=[];
  for(const [index,frame] of frames.entries()){
   const fixture={ha_install_id:frame.ha_install_id,client_type:"ios",integration:"djconnect_hacs",
    integration_version:"3.1.0",device_id:"example-device"};
   const boot=await post("/v1/install/bootstrap-proof",{...fixture,pairing_session_id:"example-pairing-"+index,
    app_bundle_id:"dev.djconnect.ios",push_environment:"sandbox"},relaySecret);
   assert.equal(boot.status,200,"fixture bootstrap");
   const install=await post("/v1/install/token",{...fixture,bootstrap_proof:(await boot.json()).bootstrap_proof,
    ha_user_hash:frame.ha_user_hash,label:"fixture-ha"});
   assert.equal(install.status,200,"fixture install");
   auth.push((await install.json()).install_token);
   const reg=await post("/v1/push/register",{ha_install_id:frame.ha_install_id,ha_user_hash:frame.ha_user_hash,
    device_id:frame.target_device_id,client_type:"ios",apns_token:tokens[index],apns_environment:"sandbox",
    app_bundle_id:"dev.djconnect.ios",app_version:"1.0.0",locale:"nl_NL",
    categories:["ask_dj","ask_dj_private_reply_v1"]},auth[index]);
   assert.equal(reg.status,200,"fixture target");
  }
  const foreign=await post("/v1/push/event",frames[0],auth[1]);
  assert.equal(foreign.status,403,"foreign HA credential must not target first installation");
  await foreign.body?.cancel();
  assert.equal(intercepts.length,0);
  for(const [index,frame] of frames.entries()){
   const result=await post("/v1/push/event",frame,auth[index]);
   assert.equal(result.status,200);
   const counted=await result.json();
   assert.equal(counted.matched,1);
   assert.equal(counted.delivered,1);
   assert.deepEqual(intercepts[index],{index,topic:"dev.djconnect.ios",expiration:String(frame.private_reply_expires_at),
    body:{aps:{alert:{title:"Ask DJ",body:"Ask DJ heeft geantwoord."},sound:"default",
     "thread-id":"ask-dj","interruption-level":"active"},event_type:"ask_dj_response",open_target:"ask_dj_private",
     client_message_id:frame.client_message_id,private_reply_expires_at:frame.private_reply_expires_at}});
  }
  assert.equal(intercepts.length,2);
  assert.equal(unexpected.length,0);
  checkRelay();
  console.log(JSON.stringify({kind:"local_core_compiled_relay_ask_observation_v1",core_source_sha:coreSha,
   relay_source_sha:expectedSource,relay_source_tree:expectedTree,package_lock_sha256:sha(lock),
   module_sha256:measured.module_sha256,observed_only:["legacy_ios_ask_dj_private_reply_two_isolated_scopes"],
   denied:["foreign_installation_credential"],locally_intercepted_synthetic_apns:intercepts.length,
   external_provider_attempts:0,joint_qualification_complete:false,activation_allowed:false}));
 } finally {await runtime.dispose();}
}finally{await rm(scratch,{recursive:true,force:true});}
