// Tests SDK generation and publishing guards with fake commands; nothing is published.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { createHash } from 'node:crypto';
import { gzipSync } from 'node:zlib';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'devkit-sdk-test-'));

try {
  const source = fs.readFileSync(path.join(root, 'components/hertz-service/files/scripts/publish-sdk.mjs.tmpl'), 'utf8');
  const script = path.join(tmp, 'publish-sdk.mjs');
  fs.writeFileSync(script, source.replaceAll('{{.Service}}', 'gateway').replaceAll('{{.CommonModule}}', 'example.com/common'));
  const mod = await import(pathToFileURL(script).href);

  const bin = path.join(tmp, 'bin');
  fs.mkdirSync(bin);
  const log = path.join(tmp, 'calls.jsonl');
  const executable = (name, body) => {
    const p = path.join(bin, name);
    fs.writeFileSync(p, `#!/usr/bin/env node\n${body}`, { mode: 0o755 });
  };
  executable('go', `
const fs = require('fs'), path = require('path');
const a = process.argv.slice(2);
const get = k => a[a.indexOf(k)+1];
fs.appendFileSync(process.env.TEST_LOG, JSON.stringify({cmd:'go', args:a, token:process.env.NPM_TOKEN || null})+'\\n');
const gateway = get('-gateway');
for (const audience of ['web','admin']) {
  const dir = path.join(get('-export-dir'), gateway, audience);
  fs.mkdirSync(dir, {recursive:true});
  fs.writeFileSync(path.join(dir,'openapi.json'), JSON.stringify({
    openapi:'3.0.3', paths:{}, 'x-gateway':gateway, 'x-audience':audience,
    'x-error-codes': audience === 'web' ? [{code:3001,name:'OrderMissing',message:'missing'}] : []
  }));
}
`);
  executable('npm', `
const fs = require('fs'), path = require('path');
const a = process.argv.slice(2);
if (a[0] === 'install') {
  const dir = path.join(a[a.indexOf('--prefix')+1], 'node_modules/openapi-typescript/bin');
  fs.mkdirSync(dir, {recursive:true});
  fs.writeFileSync(path.join(dir,'cli.js'), "require('fs').writeFileSync(process.argv[process.argv.indexOf('-o')+1], 'export interface paths {}\\\\n');");
  fs.appendFileSync(process.env.TEST_LOG, JSON.stringify({cmd:'npm',args:a,token:process.env.NPM_TOKEN || null})+'\\n');
} else if (a[0] === 'pack') {
  const result = require('child_process').spawnSync(process.env.TEST_REAL_NPM, a, { stdio: 'inherit' });
  if (result.error) throw result.error;
  process.exit(result.status ?? 1);
} else if (a[0] === 'publish') {
  const config = fs.readFileSync(a.find(x => x.startsWith('--userconfig=')).slice('--userconfig='.length),'utf8');
  fs.appendFileSync(process.env.TEST_LOG, JSON.stringify({cmd:'npm',args:a,config})+'\\n');
} else {
  process.exit(2);
}
`);

  const preload = path.join(tmp, 'fetch-mock.cjs');
  const stateFile = path.join(tmp, 'registry.json');
  const requestLog = path.join(tmp, 'requests.jsonl');
  fs.writeFileSync(preload, `
const fs = require('fs');
globalThis.fetch = async (input, options = {}) => {
  const url = String(input);
  const state = JSON.parse(fs.readFileSync(process.env.TEST_REGISTRY_STATE, 'utf8'));
  fs.appendFileSync(process.env.TEST_REQUEST_LOG, JSON.stringify({
    url, authorization: options.headers?.Authorization || null, redirect: options.redirect || null
  }) + String.fromCharCode(10));
  const u = new URL(url);
  if (state.routes && state.routes[url]) {
    const r = state.routes[url];
    if (r.error) throw new Error('network unavailable');
    return new Response(r.bodyBase64 !== undefined ? Buffer.from(r.bodyBase64, 'base64') : (r.body ?? null),
      { status: r.status || 200, headers: r.headers || {} });
  }
  const name = decodeURIComponent(u.pathname.split('/').pop());
  if (state.packages && Object.hasOwn(state.packages, name)) {
    return new Response(JSON.stringify(state.packages[name]), { status: 200 });
  }
  return new Response('not found', { status: 404 });
};
`);
  fs.writeFileSync(stateFile, '{}');

  const realNpm = process.env.PATH.split(path.delimiter)
    .map(dir => path.join(dir, 'npm')).find(file => fs.existsSync(file));
  assert.ok(realNpm, 'npm is required for SDK publishing tests');

  const base = {
    PATH: bin + path.delimiter + process.env.PATH,
    HOME: tmp,
    TEST_LOG: log,
    TEST_REAL_NPM: realNpm,
    TEST_REGISTRY_STATE: stateFile,
    TEST_REQUEST_LOG: requestLog,
    NODE_OPTIONS: `--require=${preload}`,
    npm_config_cache: path.join(tmp, 'npm-cache'),
    npm_config_update_notifier: 'false',
    SDK_NPM_SCOPE: '@shop',
    NPM_REGISTRY: 'https://packages.example.com/npm/',
    NPM_TOKEN: 'test-token',
    PUBLISH_SDK: 'true',
    IDL_DIR: path.join(tmp, 'idl'),
  };
  const out = path.join(tmp, 'out');
  const call = (command, env) => spawnSync(process.execPath, [script, command, out], {
    cwd: tmp, env: { ...base, ...env }, encoding: 'utf8',
  });
  const calls = () => fs.existsSync(log) ? fs.readFileSync(log, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse) : [];

  let r = call('generate', { GITHUB_REF_TYPE: 'tag', GITHUB_REF_NAME: 'v1.2.3' });
  assert.equal(r.status, 0, r.stderr);
  const web = path.join(out, 'gateway-web');
  assert.equal(JSON.parse(fs.readFileSync(path.join(web, 'package.json'), 'utf8')).name, '@shop/gateway-web');
  assert.equal(JSON.parse(fs.readFileSync(path.join(web, 'package.json'), 'utf8')).version, '1.2.3');
  assert.match(fs.readFileSync(path.join(web, 'index.d.ts'), 'utf8'), /interface ApiResponse/);
  assert.match(fs.readFileSync(path.join(web, 'index.js'), 'utf8'), /OrderMissing/);
  assert.doesNotMatch(fs.readFileSync(path.join(out, 'gateway-admin', 'index.js'), 'utf8'), /OrderMissing/);
  assert.ok(calls().some(c => c.cmd === 'npm' && c.args.includes('openapi-typescript@7.13.0')));
  assert.ok(calls().every(c => !c.token), 'generation must not pass the publishing token to child processes');

  const github = { GITHUB_ACTIONS: 'true', GITHUB_EVENT_NAME: 'push', GITHUB_REF_TYPE: 'tag', GITHUB_REF_NAME: 'v1.2.3' };
  const gitlab = { GITLAB_CI: 'true', CI_PIPELINE_SOURCE: 'push', CI_COMMIT_TAG: 'v1.2.3' };
  const denied = [
    {},
    { ...github, GITHUB_EVENT_NAME: 'pull_request' },
    { ...github, GITHUB_EVENT_NAME: 'pull_request_target' },
    { ...github, GITHUB_REF_TYPE: 'branch', GITHUB_REF_NAME: 'main' },
    { ...github, GITHUB_REF_NAME: 'release' },
    { ...github, PUBLISH_SDK: 'false' },
    { ...gitlab, CI_PIPELINE_SOURCE: 'merge_request_event' },
    { ...gitlab, CI_MERGE_REQUEST_IID: '4' },
    { ...gitlab, CI_COMMIT_TAG: '' },
    { ...github, NPM_REGISTRY: 'https://registry.npmjs.org/' },
    { ...github, NPM_REGISTRY: 'http://packages.example.com/' },
    { ...github, NPM_REGISTRY: '' },
    { ...github, NPM_TOKEN: '' },
  ];
  for (const env of denied) {
    r = call('publish', env);
    assert.notEqual(r.status, 0, `publishing should fail: ${JSON.stringify(env)}`);
  }
  assert.equal(calls().filter(c => c.cmd === 'npm' && c.args[0] === 'publish').length, 0);

  r = call('publish', github);
  assert.equal(r.status, 0, r.stderr);
  const gitlabRegistry = 'https://gitlab.example.com:8443/api/v4/projects/42/packages/npm/';
  const gitlabAuth = {
    ...gitlab, NPM_TOKEN: '', CI_JOB_TOKEN: 'job-token',
    CI_SERVER_URL: 'https://gitlab.example.com:8443', CI_SERVER_HOST: 'gitlab.example.com',
    NPM_REGISTRY: gitlabRegistry,
  };
  r = call('publish', gitlabAuth);
  assert.equal(r.status, 0, r.stderr);
  const published = calls().filter(c => c.cmd === 'npm' && c.args[0] === 'publish');
  assert.equal(published.length, 4);
  for (const p of published.slice(0, 2)) {
    assert.ok(p.args.includes('--registry=https://packages.example.com/npm/'));
    assert.match(p.config, /\/\/packages\.example\.com\/npm\/:_authToken=test-token/);
  }
  for (const p of published.slice(2)) {
    assert.ok(p.args.includes(`--registry=${gitlabRegistry}`));
    assert.match(p.config, /:_authToken=job-token/);
  }

  const requests = () => fs.existsSync(requestLog)
    ? fs.readFileSync(requestLog, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse) : [];
  const publishCalls = () => calls().filter(c => c.cmd === 'npm' && c.args[0] === 'publish');
  const reset = state => {
    fs.writeFileSync(stateFile, JSON.stringify(state));
    fs.writeFileSync(requestLog, '');
    fs.writeFileSync(log, '');
  };

  for (const registry of [
    'https://gitlab.example.com:8443/api/v4/projects/group%2Fproject/packages/npm/',
    'https://gitlab.example.com:8443/api/v4/groups/7/-/packages/npm/',
    'https://gitlab.example.com:8443/api/v4/packages/npm/',
  ]) {
    assert.equal(mod.isCurrentGitLabRegistry(mod.registryURL(registry), gitlabAuth), true, registry);
  }
  assert.equal(mod.isCurrentGitLabRegistry(
    mod.registryURL('https://gitlab.example.com/gitlab/api/v4/projects/42/packages/npm/'),
    { ...gitlabAuth, CI_SERVER_URL: 'https://gitlab.example.com/gitlab' }), true);

  for (const registry of [
    'https://packages.example.com/api/v4/projects/42/packages/npm/',
    'https://gitlab.example.com/api/v4/projects/42/packages/npm/',
    'https://gitlab.example.com:9443/api/v4/projects/42/packages/npm/',
    'https://gitlab.example.com.evil.test:8443/api/v4/projects/42/packages/npm/',
    'https://gitlab.example.com:8443/npm/',
    'https://gitlab.example.com:8443/api/v4/projects/42/packages/generic/',
    'https://gitlab.example.com:8443/api/v4/projects/42/packages/npm/extra/',
    'https://gitlab.example.com:8443/other/api/v4/projects/42/packages/npm/',
    'https://gitlab.example.com:8443/api/v4/projects/a%2F..%2Fb/packages/npm/',
  ]) {
    reset({});
    r = call('publish', { ...gitlabAuth, NPM_REGISTRY: registry });
    assert.notEqual(r.status, 0, `job token must not be sent to ${registry}`);
    assert.match(r.stderr, /NPM_TOKEN is required/);
    assert.equal(requests().length, 0);
    assert.equal(publishCalls().length, 0);
  }
  reset({});
  r = call('publish', { ...gitlabAuth, CI_SERVER_URL: '' });
  assert.notEqual(r.status, 0);
  assert.equal(requests().length, 0);

  // Build remote archives independently, with different timestamps and gzip
  // settings, to ensure retries compare file contents rather than archive bytes.
  const archive = (dir, change = {}, extra = {}) => {
    const files = {};
    for (const name of fs.readdirSync(dir)) files[name] = fs.readFileSync(path.join(dir, name));
    Object.assign(files, change, extra);
    const blocks = [];
    for (const [name, value] of Object.entries(files)) {
      if (value === null) continue;
      const content = Buffer.from(value);
      const header = Buffer.alloc(512);
      header.write('package/' + name, 0, 100);
      header.write('0000644\0', 100);
      header.write('0000000\0', 108);
      header.write('0000000\0', 116);
      header.write(content.length.toString(8).padStart(11, '0') + '\0', 124);
      header.write('00000000001\0', 136);
      header.fill(32, 148, 156);
      header.write('0', 156);
      header.write('ustar\0', 257);
      header.write('00', 263);
      let sum = 0;
      for (const b of header) sum += b;
      header.write(sum.toString(8).padStart(6, '0') + '\0 ', 148);
      blocks.push(header, content, Buffer.alloc((512 - content.length % 512) % 512));
    }
    blocks.push(Buffer.alloc(1024));
    return gzipSync(Buffer.concat(blocks), { level: 1 });
  };

  const registry = base.NPM_REGISTRY;
  const admin = path.join(out, 'gateway-admin');
  const adminName = '@shop/gateway-admin';
  const webName = '@shop/gateway-web';
  const lookupURL = name => registry + name.replace('/', '%2f');
  const tarballURL = registry + '@shop/gateway-admin/-/gateway-admin-1.2.3.tgz';
  const remoteState = (data = archive(admin)) => ({
    packages: {
      [adminName]: {
        name: adminName,
        versions: {
          '1.2.3': {
            name: adminName, version: '1.2.3',
            dist: {
              tarball: tarballURL,
              integrity: 'sha512-' + createHash('sha512').update(data).digest('base64'),
            },
          },
        },
      },
    },
    routes: { [tarballURL]: { bodyBase64: data.toString('base64') } },
  });

  reset(remoteState());
  r = call('publish', github);
  assert.equal(r.status, 0, r.stderr);
  assert.match(r.stdout, /skipping @shop\/gateway-admin@1\.2\.3/);
  assert.equal(publishCalls().length, 1);
  assert.equal(path.basename(publishCalls()[0].args[1]), 'gateway-web');
  assert.ok(requests().some(q => q.url === lookupURL(adminName)));
  for (const q of requests()) {
    assert.equal(q.authorization, 'Bearer test-token');
    assert.equal(q.redirect, 'manual');
  }

  const otherVersion = remoteState();
  otherVersion.packages[adminName].versions = { '1.0.0': otherVersion.packages[adminName].versions['1.2.3'] };
  reset(otherVersion);
  r = call('publish', github);
  assert.equal(r.status, 0, r.stderr);
  assert.equal(publishCalls().length, 2);

  for (const data of [
    archive(admin, { 'index.js': 'export const changed = true;\n' }),
    archive(admin, { 'schema.d.ts': null }),
    archive(admin, {}, { 'extra.js': 'extra' }),
  ]) {
    reset(remoteState(data));
    r = call('publish', github);
    assert.notEqual(r.status, 0);
    assert.match(r.stderr, /already published with different content/);
    assert.equal(publishCalls().length, 0);
  }

  // A conflict in a later package must also prevent publishing earlier ones.
  const later = remoteState();
  const webData = archive(web, { 'index.js': 'changed' });
  const webTarball = registry + 'web.tgz';
  later.packages = {
    [webName]: {
      name: webName,
      versions: { '1.2.3': { name: webName, version: '1.2.3', dist: { tarball: webTarball } } },
    },
  };
  later.routes = { [webTarball]: { bodyBase64: webData.toString('base64') } };
  reset(later);
  r = call('publish', github);
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /already published with different content/);
  assert.equal(publishCalls().length, 0);

  for (const response of [
    { status: 401 }, { status: 403 }, { status: 429 }, { status: 500 },
    { error: true }, { status: 200, body: 'not json' },
    { status: 200, body: '{}' },
    { status: 302 },
  ]) {
    reset({ routes: { [lookupURL(adminName)]: response } });
    r = call('publish', github);
    assert.notEqual(r.status, 0, `lookup must fail: ${JSON.stringify(response)}`);
    assert.equal(publishCalls().length, 0);
    assert.doesNotMatch(r.stderr, /test-token/);
  }

  for (const response of [{ status: 404 }, { status: 500 }, { bodyBase64: Buffer.from('corrupt').toString('base64') }]) {
    const state = remoteState();
    state.routes[tarballURL] = response;
    reset(state);
    r = call('publish', github);
    assert.notEqual(r.status, 0);
    assert.equal(publishCalls().length, 0);
  }

  // Same-registry redirects retain authentication; external storage does not.
  {
    const state = remoteState();
    const internal = registry + 'redirected.tgz';
    const external = 'https://storage.example.com/signed.tgz';
    state.routes[external] = state.routes[tarballURL];
    state.routes[tarballURL] = { status: 302, headers: { location: internal } };
    state.routes[internal] = { status: 307, headers: { location: external } };
    reset(state);
    r = call('publish', github);
    assert.equal(r.status, 0, r.stderr);
    const auth = url => requests().find(q => q.url === url)?.authorization;
    assert.equal(auth(internal), 'Bearer test-token');
    assert.equal(auth(external), null);
  }

  for (const target of [
    'https://packages.example.com:444/npm/file.tgz',
    'https://packages.example.com/other/file.tgz',
  ]) {
    const state = remoteState();
    const back = registry + 'back.tgz';
    state.routes[back] = state.routes[tarballURL];
    state.routes[tarballURL] = { status: 302, headers: { location: target } };
    state.routes[target] = { status: 302, headers: { location: back } };
    reset(state);
    r = call('publish', github);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(requests().find(q => q.url === target)?.authorization, null);
    assert.equal(requests().find(q => q.url === back)?.authorization, null);
  }

  {
    const state = remoteState();
    const external = 'https://storage.example.com/direct.tgz';
    state.packages[adminName].versions['1.2.3'].dist.tarball = external;
    state.routes[external] = state.routes[tarballURL];
    reset(state);
    r = call('publish', github);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(requests().find(q => q.url === external)?.authorization, null);
  }

  for (const target of ['http://storage.example.com/file.tgz', 'https://storage.example.com/missing']) {
    reset({ routes: {
      [lookupURL(adminName)]: { status: 302, headers: { location: target } },
      'https://storage.example.com/missing': { status: 404 },
    } });
    r = call('publish', github);
    assert.notEqual(r.status, 0);
    assert.equal(publishCalls().length, 0);
    assert.ok(requests().every(q => !q.url.startsWith('http://')));
  }

  assert.equal(mod.versionOf('v2.0.0-rc.1'), '2.0.0-rc.1');
  assert.equal(mod.versionOf('v01.0.0'), null);
  console.log('publish-sdk tests passed');
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}
