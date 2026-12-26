'use strict';
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const permissions = new Set([
  'GET /prediction/models',
  'POST /prediction/price',
  'GET /construction-businesses',
]);
const ttl = 24 * 60 * 60 * 1000;
const shortPin = /^[0-9]{4}$/;
const pinFailureLimit = 5;
const pinFailureWindow = 60 * 60 * 1000;
const names = ['DASHBOARD_PASSWORD', 'SCANNER_API_SECRET', 'SCANNER_DEV_API_SECRET'];

// Read only these names. Do not add credentials to the environment of crawler children.
function settings(env = process.env, file = path.join(os.homedir(), '.config/heavyequip-dashboard/api.env')) {
  const saved = {};
  if (fs.existsSync(file)) {
    const info = fs.lstatSync(file);
    if (!info.isFile() || (info.mode & 0o077) || (process.getuid && info.uid !== process.getuid())) {
      throw new Error('Dashboard api.env must be owner-only');
    }
    for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
      if (!line.trim() || line.startsWith('#')) continue;
      const idx = line.indexOf('='), key = line.slice(0, idx);
      if (idx < 1 || !names.includes(key) || Object.hasOwn(saved, key)) throw new Error('Invalid dashboard api.env');
      saved[key] = line.slice(idx + 1);
    }
  }
  const [password, prod, dev] = names.map(key => env[key] ?? saved[key] ?? '');
  const keys = [prod, dev].filter(Boolean);
  if ((password.length < 16 && !shortPin.test(password)) || password !== password.trim() ||
      keys.some(k => !/^[a-f0-9]{64}$/i.test(k)) || new Set([password, ...keys]).size !== keys.length + 1) {
    throw new Error('Configure independent dashboard password and scanner API credentials');
  }
  return { password, keys };
}

function equal(value, expected) {
  if (typeof value !== 'string' || !expected) return false;
  const actual = Buffer.from(value), required = Buffer.from(expected);
  return actual.length === required.length && crypto.timingSafeEqual(actual, required);
}

function registerAccess(app, {password, keys} = settings(), now = Date.now) {
  const sessions = new Map();
  const limitPin = shortPin.test(password);
  const pinFailures = [];
  const secure = process.env.NODE_ENV === 'production';
  const name = secure ? '__Host-scan-session' : 'scan-session';
  const options = { path: '/', httpOnly: true, secure, sameSite: 'strict' };
  function current(req) {
    const cookie = (req.get('cookie') || '').split(';').map(v => v.trim()).find(v => v.startsWith(name + '='));
    return cookie?.slice(name.length + 1);
  }
  app.use('/api', (_req, res, next) => { res.set('Cache-Control', 'private, no-store'); next(); });
  app.post('/api/auth/verify', (req, res) => {
    if (!req.is('application/json') || typeof req.body?.password !== 'string') {
      return res.status(401).json({ ok: false, error: '비밀번호가 올바르지 않습니다.' });
    }
    const time = now();
    if (limitPin) {
      while (pinFailures.length && pinFailures[0] <= time - pinFailureWindow) pinFailures.shift();
      if (pinFailures.length >= pinFailureLimit) {
        res.set('Retry-After', String(Math.ceil((pinFailures[0] + pinFailureWindow - time) / 1000)));
        return res.status(429).json({ ok: false, error: '로그인 시도 횟수를 초과했습니다. 잠시 후 다시 시도해 주세요.' });
      }
    }
    if (!equal(req.body.password, password)) {
      if (limitPin) pinFailures.push(time);
      return res.status(401).json({ ok: false, error: '비밀번호가 올바르지 않습니다.' });
    }
    sessions.delete(current(req));
    for (const [id, end] of sessions) if (end <= now()) sessions.delete(id);
    if (sessions.size >= 256) sessions.delete(sessions.keys().next().value);
    const id = crypto.randomBytes(32).toString('hex');
    sessions.set(id, now() + ttl);
    res.cookie(name, id, { ...options, maxAge: ttl });
    res.json({ ok: true, expiresInSeconds: ttl / 1000 });
  });
  app.use('/api', (req, res, next) => {
    const provided = req.get('x-scanner-api-secret');
    if (provided !== undefined) {
      if (!keys.some(key => equal(provided, key))) return res.status(401).json({error: '인증이 필요합니다.'});
      if (!permissions.has(req.method + ' ' + req.path)) return res.status(403).json({error: '허용되지 않은 API입니다.'});
      return next();
    }
    const id = current(req);
    if (req.get('x-dashboard-request') !== '1' || !(sessions.get(id) > now())) {
      return res.status(401).json({error: '인증이 필요합니다.'});
    }
    next();
  });
  app.get('/api/auth/session', (_req, res) => res.json({ ok: true }));
  app.post('/api/auth/logout', (req, res) => {
    sessions.delete(current(req));
    res.clearCookie(name, options).sendStatus(204);
  });
}

module.exports = { registerAccess, settings, names };
