'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const express = require('express');
const {randomBytes} = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {registerAccess,settings} = require('./access.cjs');
const secret = () => randomBytes(32).toString('hex');
const env = {DASHBOARD_PASSWORD: secret(), SCANNER_API_SECRET: secret(), SCANNER_DEV_API_SECRET: secret()};
const missing = path.join(os.tmpdir(), secret());
const sample = settings(env,missing);
test('no default credential, duplicate, malformed, or world-readable file', t => {
  assert.throws(() => settings({},missing));
  assert.throws(() => settings({...env, SCANNER_API_SECRET:'bad'},missing));
  assert.throws(() => settings({...env, SCANNER_API_SECRET:env.DASHBOARD_PASSWORD},missing));
  assert.throws(() => settings({...env, SCANNER_API_SECRET:env.SCANNER_DEV_API_SECRET},missing));
  fs.writeFileSync(missing, Object.entries(env).map(pair => pair.join('=')).join('\n'), {mode:0o600, flag:'wx'});
  t.after(() => fs.unlinkSync(missing));
  assert.deepEqual(settings({},missing),sample);
  fs.chmodSync(missing,0o644);
  assert.throws(() => settings({},missing));
});
async function setup(t, options = sample) {
  const app=express();
  app.use(express.json());
  let clock=Date.now();
  registerAccess(app,options,()=>clock);
  app.use('/api', (_req,res) => res.json({ok:true}));
  const server=app.listen(0,'127.0.0.1');
  await new Promise(resolve => server.once('listening', resolve));
  t.after(()=>{server.close();server.closeAllConnections();});
  return { call: (url,headers={},method='GET',body)=>fetch('http://127.0.0.1:'+server.address().port+'/api'+url,{method,headers,body}),
    expire:()=>clock+=86400000 };
}
test('service credentials work strictly for the three method and path pairs',async t=>{
  const {call}=await setup(t);
  for(const key of sample.keys) {
    const h={'x-scanner-api-secret':key};
    for (const [url,m] of [['/prediction/models?q=DX','GET'],['/prediction/price','POST'],['/construction-businesses?page=1','GET']]) {
      const res=await call(url,h,m);
      assert.equal(res.status,200);
      assert.match(res.headers.get('cache-control'),/no-store/);
    }
    for (const [url,m] of [['/auth/session','GET'],['/construction-businesses/sync','POST'],['/owners','GET'],['/prediction/models','POST'],['/prediction/price','GET'],['/crawl-tasks/start','POST'],['/construction-businesses/','GET']]) {
      assert.equal((await call(url,h,m)).status,403);
    }
  }
  for(const headers of [{},{'x-dashboard-password':sample.password},{'x-scanner-api-secret':secret()},{'x-scanner-api-secret':sample.password}]) {
    assert.equal((await call('/prediction/models',headers)).status,401);
  }
});
test('dashboard uses an opaque session, checks request header, expiration and logout',async t=>{
  const {call,expire}=await setup(t);
  const login=password=>call('/auth/verify',{'content-type':'application/json'},'POST',JSON.stringify({password}));
  assert.equal((await login(sample.keys[0])).status,401);
  assert.equal((await login([sample.password])).status,401);
  async function signIn(){
    const res=await login(sample.password);
    assert.equal(res.status,200);
    const cookie=res.headers.get('set-cookie');
    assert.match(cookie,/HttpOnly/);
    assert.match(cookie,/SameSite=Strict/);
    if(process.env.NODE_ENV==='production') assert.match(cookie,/; Secure/);
    assert.ok(!cookie.includes(sample.password));
    return {cookie:cookie.split(';')[0],'x-dashboard-request':'1'};
  }
  const h=await signIn();
  assert.equal((await call('/auth/session',h)).status,200);
  assert.equal((await call('/owners',{cookie:h.cookie})).status,401);
  assert.equal((await call('/owners',{...h,'x-scanner-api-secret':env.SCANNER_API_SECRET})).status,403);
  assert.equal((await call('/auth/logout',h,'POST')).status,204);
  assert.equal((await call('/owners',h)).status,401);
  const h2=await signIn();expire();
  assert.equal((await call('/auth/session',h2)).status,401);
});
test('explicit PIN limits failed logins across clients without affecting the service API', async t => {
  const pin = '2701';
  const options = settings({...env, DASHBOARD_PASSWORD: pin}, missing);
  assert.throws(() => settings({...env, DASHBOARD_PASSWORD: 'short'}, missing));
  const {call,expire} = await setup(t, options);
  const attempt = (password, client = 'one') => call('/auth/verify',
    {'content-type':'application/json', 'x-forwarded-for':client}, 'POST', JSON.stringify({password}));
  for (let i=0; i<5; i++) assert.equal((await attempt('0000')).status,401);
  const limited = await attempt(pin, 'two');
  assert.equal(limited.status,429);
  assert.equal(limited.headers.get('retry-after'),'3600');
  assert.equal((await call('/prediction/models',{'x-scanner-api-secret':options.keys[0]})).status,200);
  expire();
  assert.equal((await attempt(pin)).status,200);
});
