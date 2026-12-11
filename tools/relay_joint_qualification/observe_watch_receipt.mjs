/** Diagnostic only: a fixture around exact Relay source, never the official
 * assembled Watch Worker. The closed official module is tested separately. */
import assert from "node:assert/strict";
import {createHash, randomBytes} from "node:crypto";
import {execFileSync} from "node:child_process";
import {mkdtemp,readFile,readdir,realpath,rm} from "node:fs/promises";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {dirname,isAbsolute,join,resolve} from "node:path";
import {fileURLToPath} from "node:url";

const [apiPath,expected,extra]=process.argv.slice(2);
assert(isAbsolute(apiPath)&&/^[a-f0-9]{40}$/.test(expected)&&!extra);
const core=resolve(dirname(fileURLToPath(import.meta.url)),"../..");
const relay=await realpath(apiPath);
const git=(cwd,...args)=>execFileSync("git",args,{cwd,encoding:"ascii",timeout:10000,
 env:{...Object.fromEntries(Object.entries(process.env).filter(([k])=>!k.startsWith("GIT_"))),
 GIT_NO_REPLACE_OBJECTS:"1",GIT_NO_LAZY_FETCH:"1",GIT_TERMINAL_PROMPT:"0"}}).trim();
assert.equal(git(relay,"rev-parse","HEAD"),expected);
for(const root of [relay,core])assert.equal(git(root,"status","--porcelain","--untracked-files=normal"),"");
const cwd=await mkdtemp(join(await realpath(tmpdir()),"core-relay-watch."));
const hash=value=>createHash("sha256").update(value).digest("hex");
const req=createRequire(join(relay,"package.json"));
const {build}=req("esbuild"), wrangler=req("wrangler");
const {Miniflare,convertV4MiniflareOptions,Log,LogLevel}=createRequire(req.resolve("wrangler"))("miniflare");
const realm={installation:"SYNTHETIC-watch-installation",owner:"b".repeat(64),device:"djconnect-watchos-ABCDEF123458",
 credential:"fixture-watch-credential",token:randomBytes(32).toString("hex")};
const fixture=`
import {DurableObject} from "cloudflare:workers";
import {upsertRegistration} from "./src/repositories/registrations";
import {createWatchIndependentCoreAckVerifier,watchCoreAckAnchorSchema} from "./src/watch-lifecycle/shared-watch-core-ack-verifier";
import {createWatchOrdinaryAckClaim} from "./src/watch-lifecycle/shared-watch-ordinary-ack-claim";
import {watchRestoreActorName} from "./src/watch-lifecycle/dispatch-identity";
import {canonical} from "./src/surface-push/wire";
import {sha256Hex} from "./src/crypto";
export class DiagnosticOwner extends DurableObject {
 async claim(x) {
  const v=JSON.parse(x.witness.body), jwk=x.public_key, kid=x.witness.kid;
  // Test setup represents out-of-band provisioning from approved Core fixture.
  // Never exposed as an independent operator or onboarding path in product.
  const fp=await sha256Hex(canonical(jwk)), binding=canonical(["DJC-WATCH-CORE-ORDINARY-ACK-ANCHOR-V1",kid,fp,
   v.scope,v.owner_hash,v.device,v.credential,v.machine_generation,v.core_pair]);
  if(x.provision){
   try {this.ctx.storage.sql.exec(watchCoreAckAnchorSchema);} catch(err){if(!String(err).includes("already exists"))throw err;}
   this.ctx.storage.sql.exec("INSERT INTO watch_core_ack_anchor_v1 VALUES (1,?,'active',?) ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision,state=excluded.state,binding=excluded.binding",
    x.revision,binding);
   await this.ctx.storage.sync();
   if(x.observationOnly)return "provisioned_fixture";
  }
  if(x.withdraw){
   const rows=this.ctx.storage.sql.exec("UPDATE watch_core_ack_anchor_v1 SET revision=?,state='withdrawn' WHERE singleton=1 AND revision=? AND state='active' AND binding=? RETURNING singleton",
    x.revision,x.revision-1,binding).toArray();
   if(rows.length!==1)throw Error("fixture independent withdrawal did not reach exact active anchor");
   await this.ctx.storage.sync();
   return "withdrawn_fixture";
  }
  const opts={actor:this.ctx,namespace:this.env.DIAGNOSTIC_OWNER};
  return createWatchOrdinaryAckClaim({...opts,db:this.env.DB,verifyHostWitness:createWatchIndependentCoreAckVerifier(
    opts,{kid,publicKey:jwk,fingerprintSha256:fp})})({operation:v.operation,receipt:v.receipt},x.witness,AbortSignal.timeout(6000));
 }
}
export default {async fetch(request,env){
 const path=new URL(request.url).pathname;
 if(path==="/fixture-write"&&request.method==="POST"){
  const {operation}=await request.json(), f=env.REALM;
  const ack=await upsertRegistration(env.DB,env,{ha_install_id:f.installation,ha_user_hash:f.owner,device_id:f.device,
   apns_token:f.token,app_bundle_id:"dev.djconnect.ios.watch",apns_environment:"production",client_type:"watchos",
   categories:[],registration_receipt_version:1},f.credential,{operation,installation:f.installation,ownerHash:f.owner,deviceId:f.device});
  return ack?Response.json({registration:ack.id}):new Response(null,{status:500});
 }
 if(path==="/fixture-read"&&request.method==="POST"){
  const {operation}=await request.json();
  const receipt=await env.DB.prepare("SELECT * FROM watch_ordinary_ack_receipts_v1 WHERE operation=?").bind(operation).first();
  return receipt?Response.json({receipt,digest:await sha256Hex(canonical(["DJC-WATCH-PRIVATE-ORDINARY-ACK-RECEIPT-V1",receipt]))}):
   new Response(null,{status:404});
 }
 if(path==="/fixture-claim"&&request.method==="POST"){
  const x=await request.json(), v=JSON.parse(x.witness.body), name=await watchRestoreActorName(v.scope);
  const state=await env.DIAGNOSTIC_OWNER.get(env.DIAGNOSTIC_OWNER.idFromName(name)).claim(x);
  return Response.json({state});
 }
 return new Response(null,{status:404});
}};
`;
try{
 const modules=join(cwd,"official");
 execFileSync(process.execPath,[join(relay,"deployment/watch-lifecycle/compile-integrated-closed.mjs"),relay,expected,modules],
  {cwd:relay,env:{PATH:process.env.PATH},timeout:60000});
 const closed=JSON.parse(execFileSync(process.execPath,[join(relay,"qualification/cross-runtime/check-compiled-closed.mjs"),
  relay,modules,expected],{encoding:"utf8",timeout:60000}));
 assert.equal(closed.production_eligible,false);
 assert.equal(closed.activation_allowed,false);
 assert.equal(closed.outbound_attempts,0);
 assert.deepEqual(closed.private_bindings,{rpc:[403,403,403],actor:[403,403,403]});
 const blob=await build({absWorkingDir:relay,stdin:{contents:fixture,resolveDir:relay,loader:"ts"},
  format:"esm",bundle:true,platform:"browser",external:["cloudflare:workers"],target:"es2024",write:false});
 let trapped=0;
 const runtime=new Miniflare({...convertV4MiniflareOptions({workers:[{
  name:"watch-receipt-diagnostic",modulesRoot:cwd,modules:[{type:"ESModule",path:join(cwd,"watch-fixture.mjs"),contents:blob.outputFiles[0].text}],
  compatibilityDate:"2026-06-20",compatibilityFlags:["nodejs_compat"],d1Databases:{DB:"watch-receipt-fixture"},
  durableObjects:{DIAGNOSTIC_OWNER:{className:"DiagnosticOwner",useSQLite:true}},
  bindings:{REALM:realm,APNS_TOPIC_IOS:"dev.djconnect.ios",APNS_TOPIC_MACOS:"dev.djconnect.mac",
   APNS_TOPIC_WATCHOS:"dev.djconnect.ios.watch",APNS_ENVIRONMENT:"production",
   APNS_TOKEN_ENCRYPTION_KEY:randomBytes(32).toString("base64")},
  outboundService:()=>{trapped++;return new Response(null,{status:503});},
 }],d1Persist:false,durableObjectsPersist:false,log:new Log(LogLevel.NONE)}),host:"127.0.0.1",port:0,enableDevRegistry:false});
 try {
  assert.equal((await runtime.ready).hostname,"127.0.0.1");
  const db=await runtime.getD1Database("DB","watch-receipt-diagnostic");
  const migrations=join(relay,"migrations");
  for(const name of (await readdir(migrations)).filter(n=>/^\d{4}_.+\.sql$/.test(n)).sort()){
   for(const sql of wrangler.unstable_splitSqlQuery(await readFile(join(migrations,name),"utf8")))await db.prepare(sql).run();
  }
  await db.prepare("INSERT INTO install_tokens(id,ha_install_id,ha_user_hash,token_hash,token_prefix) VALUES(?,?,?,?,?)")
   .bind(realm.credential,realm.installation,realm.owner,hash("synthetic-token"),"fixture").run();
  const worker=await runtime.getWorker("watch-receipt-diagnostic");
  const call=async(path,value)=>{
   const response=await worker.fetch("https://diagnostic-fixture.invalid"+path,{method:"POST",
    headers:{"content-type":"application/json"},body:JSON.stringify(value)});
   assert.equal(response.status,200,path);
   return await response.json();
  };
  const make=async(suffix)=>{
   const operation="receipt-"+suffix, started=Date.now();
   const ack=await call("/fixture-write",{operation});
   const ack_ms=Date.now();
   const {receipt,digest}=await call("/fixture-read",{operation});
   const frame={receipt,receipt_sha256:digest,ack_registration:ack.registration,expected_token_sha256:hash(realm.token),
    expected_owner_hash:realm.owner,expected_credential:realm.credential,started_ms:started,ack_ms,
    claim_operation:"claim-"+suffix};
   const out=JSON.parse(execFileSync(process.env.DJC_CORE_TEST_PYTHON??"python3",
    [join(core,"tools/relay_joint_qualification/capture_watch_receipt.py")],{input:JSON.stringify(frame),cwd:core,
     env:{PATH:process.env.PATH,PYTHONPATH:core,PYTHONDONTWRITEBYTECODE:"1"},
     encoding:"utf8",timeout:15000,maxBuffer:16384}));
   return {witness:out.envelope,public_key:out.public_key};
  };
  const fresh=await make("fresh");
  assert.deepEqual(await call("/fixture-claim",{...fresh,provision:true,revision:1}),{state:"staged_non_delivery"});
  assert.deepEqual(await call("/fixture-claim",fresh),{state:"denied"});
  const withdrawn=await make("withdrawn");
  assert.deepEqual(await call("/fixture-claim",{...withdrawn,provision:true,observationOnly:true,revision:2}),{state:"provisioned_fixture"});
  assert.deepEqual(await call("/fixture-claim",{...withdrawn,withdraw:true,revision:3}),{state:"withdrawn_fixture"});
  assert.deepEqual(await call("/fixture-claim",withdrawn),{state:"denied"});
  assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM watch_ordinary_ack_claims_v1").first("n"),1);
  assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM protected_watch_registrations").first("n"),0);
  assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM registrations WHERE moment_owner_hash IS NOT NULL OR moment_opt_in_id IS NOT NULL").first("n"),0);
  assert.equal(trapped,0);
  console.log(JSON.stringify({kind:"local_core_pair_relay_watch_receipt_staging_fixture_v1",
   core_source_sha:git(core,"rev-parse","HEAD"),relay_source_sha:expected,relay_source_tree:git(relay,"rev-parse","HEAD^{tree}"),
   source_fixture_sha256:hash(blob.outputFiles[0].contents),official_compiled_watch_rpc_closed:true,
   durable_real_core_pair:true,fresh_independent_signed_receipt:true,staged_non_delivery:1,
   denied:["replay","withdrawn_actor_anchor"],protected_recipients:0,provider_attempts:0,
   actual_compiled_watch_positive:false,joint_qualification_complete:false,activation_allowed:false}));
 } finally {await runtime.dispose();}
}finally{await rm(cwd,{recursive:true,force:true});}
