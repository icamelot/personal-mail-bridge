import assert from "node:assert/strict";
import { test } from "node:test";
import { createServer } from "node:http";
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { spawn, execFileSync } from "node:child_process";
import { once } from "node:events";
import { randomUUID } from "node:crypto";
import { setTimeout as sleep } from "node:timers/promises";

let offline = process.env.BRIDGE_IN_PROCESS === "1";
if (!offline) {
  const probe = createServer();
  try {
    await listen(probe);
  } catch (error) {
    if (!["EPERM", "EACCES"].includes(error.code)) throw error;
    offline = true;
  } finally {
    if (probe.listening) probe.close();
  }
}
if (offline) {
  console.warn("In-process Worker test mode. Wrangler and HTTP sockets are bypassed.");
  execFileSync("node_modules/.bin/tsc", ["--outDir", "dist/server"], {stdio: "inherit"});
}
const nativeFetch = globalThis.fetch;
async function listen(server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return server.address().port;
}

async function start(t, vars) {
  if (offline) {
    const worker = (await import("../dist/server/index.js")).default;
    const base = "https://bridge.invalid";
    const upstream = globalThis.fetch;
    globalThis.fetch = (url, init) => url.startsWith(base)
      ? worker.fetch(new Request(url, init), vars)
      : upstream(url, init);
    t.after(() => { globalThis.fetch = nativeFetch; });
    return base;
  }
  const probe = createServer();
  const port = await listen(probe);
  probe.close();
  const base = "http://127.0.0.1:" + port;
  const child = spawn("node_modules/.bin/wrangler", [
    "dev", "--local", "--ip", "127.0.0.1", "--port", String(port), "--inspector-port", "0",
    ...Object.entries(vars).flatMap(([k,v]) => ["--var", k + ":" + v]),
  ], {
    detached: true, stdio: "ignore",
    env: { ...process.env, CHOKIDAR_USEPOLLING: process.env.CHOKIDAR_USEPOLLING ?? "1",
      WRANGLER_SEND_METRICS: "false", CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV: "false" },
  });
  t.after(async () => {
    if (child.exitCode === null && !child.signalCode) {
      process.kill(-child.pid, "SIGTERM");
      await once(child, "exit");
    }
  });
  for (let i = 0; i < 150 && child.exitCode === null; i++) {
    if ((await fetch(base + "/health").catch(() => null))?.ok) return base;
    await sleep(100);
  }
  throw Error("wrangler dev failed to start");
}

function rpc(base, method, params, id = 1) {
  return fetch(base + "/mcp", { method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({jsonrpc:"2.0", method, params, id: id ?? undefined}) });
}

test("missing D1 credentials", async t => {
  const base = await start(t, { CF_API_TOKEN: " " });
  const response = await rpc(base, "tools/call", {name:"list_mail_events"});
  assert.deepEqual((await response.json()).error, {code:-32002,
    message:"Cloudflare D1 REST credentials (CF_ACCOUNT_ID, CF_D1_DATABASE_ID, CF_API_TOKEN) are required"});
});

test(offline ? "private MCP in process with SQLite" : "private MCP via Wrangler and SQLite D1 REST", async t => {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync("../migrations/0001_create_mail_events.sql", "utf8"));
  db.exec(readFileSync("../migrations/0002_create_mail_drafts.sql", "utf8"));
  db.exec(readFileSync("../migrations/0003_create_mail_cursors.sql", "utf8"));
  const [account, database, token] = Array.from({length:3}, () => randomUUID());
  let failure = 0;
  const handle = async (req,res) => {
    assert.equal(req.method, "POST");
    assert.equal(req.url, `/accounts/${account}/d1/database/${database}/query`);
    assert.equal(req.headers.authorization, "Bearer " + token);
    let body = "";
    for await (const part of req) body += part;
    const {sql, params} = JSON.parse(body);
    assert.match(sql, /^(SELECT |INSERT INTO mail_drafts |INSERT INTO mail_cursors )/);
    if (failure) {
      res.statusCode = failure;
      return res.end(JSON.stringify({success:false,errors:[token]}));
    }
    res.end(JSON.stringify({success:true,result:[{success:true,results:db.prepare(sql).all(...params)}]}));
  };
  const server = createServer(handle);
  if (offline) {
    globalThis.fetch = async (url, init) => {
      let response;
      await handle({method:init.method,url:new URL(url).pathname,headers:{authorization:init.headers.Authorization},
        *[Symbol.iterator]() { yield init.body; }},
        {end(body) { response = new Response(body,{status:this.statusCode ?? 200}); }});
      return response;
    };
  }
  t.after(() => { if (server.listening) server.close(); db.close(); });
  const base = await start(t, { CF_API_BASE:offline ? "https://d1.invalid" : "http://127.0.0.1:" + await listen(server),
    CF_ACCOUNT_ID:account, CF_D1_DATABASE_ID:database, CF_API_TOKEN:token });
  const send = async (method, params) => (await rpc(base, method, params)).json();
  const call = (args, name="list_mail_events") => send("tools/call", {name, arguments:args});
  async function payload(...args) {
    const {result,error} = await call(...args);
    assert.equal(error, undefined);
    assert.equal(result.isError, false);
    assert.deepEqual(JSON.parse(result.content[0].text),result.structuredContent);
    return result.structuredContent;
  }
  const versions = ["2026-07-28","2025-03-26","2024-11-05"];
  assert.deepEqual((await send("server/discover")).result.supportedVersions, versions);
  for (const protocolVersion of versions)
    assert.equal((await send("initialize",{protocolVersion})).result.protocolVersion,protocolVersion);
  const tools = (await send("tools/list")).result.tools;
  assert.deepEqual(tools.map(x=>x.name),["list_mail_events","get_mail_detail","create_mail_draft","list_mail_drafts","get_mail_cursor","set_mail_cursor"]);
  for (const tool of tools) {
    assert.equal(tool.inputSchema.additionalProperties,false);
    const readOnly = !["create_mail_draft","set_mail_cursor"].includes(tool.name);
    assert.equal(tool.annotations.readOnlyHint, readOnly);
    assert.equal(tool.annotations.destructiveHint, false);
    assert.equal(tool.annotations.openWorldHint, false);
  }
  assert.equal((await rpc(base,"notifications/initialized",{},null)).status,202);
  assert.deepEqual((await send("ping")).result,{});
  assert.equal((await fetch(base+"/mcp",{method:"OPTIONS"})).status,204);
  assert.equal((await fetch(base+"/mcp")).status,405);
  assert.equal((await fetch(base+"/mcp",{headers:{Origin:"https://example.org"}})).status,403);
  const empty = next_after_id => ({events:[],next_after_id,has_more:false});
  assert.deepEqual(await payload({}),empty(0));
  assert.deepEqual(await payload({after_id:9}),empty(9));
  for (const box of ["qq","163","pku","qq"])
    db.prepare("INSERT INTO mail_events VALUES(NULL,?,?, 'private-sender','private-subject','private-snippet','private-body','date','date')").run(randomUUID(),box);
  const home = await (await fetch(base+"/")).text();
  assert.match(home,/不展示/);
  for (const secret of [account,database,token,"private-"]) assert.ok(!home.includes(secret));
  assert.deepEqual(await (await fetch(base+"/health")).json(),{ok:true,configured:true,service:"personal-mail-bridge"});
  assert.deepEqual(await payload({}),empty(4));
  for (const [mailbox,ids] of Object.entries({qq:[1,4],"163":[2],pku:[3]})) {
    assert.deepEqual(await payload({mailbox}),empty(ids.at(-1)));
    assert.deepEqual((await payload({after_id:0,mailbox})).events.map(e=>e.id),ids);
  }
  for (const after_id of [0,2]) {
    const page = await payload({after_id,limit:2});
    assert.equal(page.has_more,after_id===0);
    assert.equal(page.next_after_id,after_id+2);
    assert.deepEqual(page.events.map(e=>e.id),[after_id+1,after_id+2]);
    assert.ok(!("body_preview" in page.events[0]));
  }
  assert.deepEqual(await payload({after_id:4}),empty(4));
  const detail = "get_mail_detail";
  assert.equal((await payload({id:1},detail)).body_preview,"private-body");
  assert.deepEqual((await call({id:5},detail)).error,{code:-32602,message:"Mail event not found"});
  for (const args of [{},{id:0},{id:1.1},{id:"1"},{id:1,x:true}])
    assert.equal((await call(args,detail)).error.code,-32602);
  for (const args of [null,[],{limit:0},{limit:101},{limit:null},{limit:1.2},{after_id:-1},{after_id:"0"},{mailbox:"other"},{sql:"SELECT"}])
    assert.equal((await call(args)).error.code,-32602);
  const draft = await payload({mailbox:"pku",to:"alice@example.org",cc:"bob@example.org",subject:"Hello",body:"Line 1\nLine 2"},"create_mail_draft");
  assert.equal(draft.id, 1);
  assert.equal(draft.mailbox, "pku");
  assert.equal(draft.status, "pending");
  const listed = await payload({mailbox:"pku",status:"pending"},"list_mail_drafts");
  assert.equal(listed.drafts.length, 1);
  assert.equal(listed.drafts[0].to_addr, "alice@example.org");
  assert.equal(listed.drafts[0].cc_addr, "bob@example.org");
  assert.equal((await payload({status:"saved"},"list_mail_drafts")).drafts.length, 0);
  for (const bad of [
    {mailbox:"other",to:"a@b.c",subject:"s",body:"b"},
    {mailbox:"qq",to:"no-at-sign",subject:"s",body:"b"},
    {mailbox:"qq",to:"a@b.c\r\nBcc: evil@x.com",subject:"s",body:"b"},
    {mailbox:"qq",to:"a@b.c",subject:"bad\nsubject",body:"b"},
    {mailbox:"qq",to:"a@b.c",cc:"bad-cc",subject:"s",body:"b"},
    {mailbox:"qq",to:"a@b.c",subject:"",body:"b"},
  ]) assert.equal((await call(bad,"create_mail_draft")).error.code,-32602);
  assert.deepEqual(await payload({},"get_mail_cursor"),{scope:"all",initialized:false,last_id:0,updated_at:""});
  const c1 = await payload({last_id:10},"set_mail_cursor");
  assert.equal(c1.initialized, true);
  assert.equal(c1.last_id, 10);
  const c2 = await payload({last_id:5},"set_mail_cursor");
  assert.equal(c2.last_id, 10);
  assert.equal((await payload({},"get_mail_cursor")).last_id, 10);
  for (const bad of [{scope:"invalid"},{last_id:-1},{last_id:"1"}])
    assert.equal((await call(bad,"set_mail_cursor")).error.code,-32602);
  for (failure of [500,200]) {
    const response = await call({});
    assert.equal(response.error.code,-32001);
    assert.ok(!JSON.stringify(response).includes(token));
  }
});
