import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { once } from 'node:events';
import { AiConfigService } from '../../server/ai-config.mjs';
import { providerCatalog } from '../../server/config.mjs';
import { config } from './fixtures.mjs';

test('original PR flat settings migrate once into independently managed providers', t => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'study-ai-migration-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const configuration = { ...config, aiConfigPath: path.join(directory, 'ai-config.json') };
  fs.writeFileSync(configuration.aiConfigPath, JSON.stringify({ version: 1, value: {
    baseUrl: 'https://saved.example/v1', apiKey: 'original-pr-model-key', model: 'saved-model',
  } }));
  const migrated = new AiConfigService(configuration);
  assert.equal(migrated.effectiveLlm().key, 'original-pr-model-key');
  assert.equal(migrated.effectiveLlm().baseUrl, 'https://saved.example/v1');
  assert.equal(migrated.effectiveLlm().model, 'saved-model');
  assert.equal(migrated.effectiveConfig().jev.key, config.jev.key);
  assert.equal(migrated.stored.version, 2);
  assert.equal(migrated.masked().providers.llm.keyTail, '-key');
  migrated.update({ provider: 'llm', clearKey: true, enabled: false });
  const restarted = new AiConfigService({ ...configuration, llm: { ...config.llm, key: 'changed-environment-secret' } });
  assert.equal(restarted.effectiveLlm().key, '');
  assert.equal(restarted.effectiveLlm().baseUrl, 'https://saved.example/v1');
  assert.equal(restarted.effectiveLlm().model, 'saved-model');
});

test('legacy address edits never send bootstrap credentials to another service', t => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'study-ai-address-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const configuration = { ...config, aiConfigPath: path.join(directory, 'ai-config.json') };
  fs.writeFileSync(configuration.aiConfigPath, JSON.stringify({ version: 1, value: {
    baseUrl: 'https://other.example/v1', apiKey: '', model: 'other-model',
  } }));
  const migrated = new AiConfigService(configuration);
  assert.equal(migrated.ready(), false);
  assert.equal(migrated.effectiveLlm().key, '');
  assert.equal(migrated.effectiveConfig().vision.key, config.vision.key);
});

test('v2 configs missing jev authRequired/vision upgrade cleanly without overwriting saved values', t => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'study-ai-jev-upgrade-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const configuration = { ...config, aiConfigPath: path.join(directory, 'ai-config.json') };
  const initial = new AiConfigService(configuration);
  const legacyV2 = structuredClone(initial.stored);
  legacyV2.providers.jev = { baseUrl: 'https://custom-jev.example/v1', apiKey: 'saved-jev-key', model: 'jev-custom', enabled: true, timeout: 30000 };
  fs.writeFileSync(configuration.aiConfigPath, JSON.stringify({ version: 1, value: legacyV2 }));
  const upgraded = new AiConfigService(configuration);
  const jev = upgraded.effectiveConfig().jev;
  assert.equal(jev.baseUrl, 'https://custom-jev.example/v1');
  assert.equal(jev.key, 'saved-jev-key');
  assert.equal(jev.model, 'jev-custom');
  assert.equal(jev.authRequired, true);
  assert.equal(jev.vision, false);
});

test('self-hosted GS1 supports no-auth catalog readiness, presets, and strict /systemone test validation', async t => {
  let mode = 'valid';
  const requests = [];
  const upstream = http.createServer(async (req, res) => {
    let raw = ''; for await (const chunk of req) raw += chunk;
    requests.push({ url: req.url, auth: req.headers.authorization, body: JSON.parse(raw) });
    res.writeHead(200, { 'Content-Type': 'application/json' });
    if (mode === 'valid') {
      res.end(JSON.stringify({ model: 'bigai/GS1-4B', answers: { answer: { type: 'choice', choice: 'A', probabilities: { A: 0.9, B: 0.1 }, confidence: 0.8 } } }));
    } else {
      res.end(JSON.stringify({ model: 'broken', answers: { answer: { type: 'choice', choice: 'A', probabilities: { A: 0.2, B: 0.2 }, confidence: 0.5 } } }));
    }
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  t.after(() => { upstream.closeAllConnections(); upstream.close(); });
  const baseUrl = `http://127.0.0.1:${upstream.address().port}/v1`;

  const models = new AiConfigService({ ...config, jev: { baseUrl: 'https://api.typesafe.ai/v1', key: '', model: 'jev-latest', timeout: 45000 }, vision: { ...config.vision, enabled: false, key: '' } }, { persist: false });
  assert.equal(models.masked().jevPresets.gs1.authRequired, false);
  assert.equal(providerCatalog(models.effectiveConfig()).jev.ready, false);

  models.update({ provider: 'jev', baseUrl, model: 'bigai/GS1-4B', authRequired: false, vision: true, enabled: true });
  const catalog = providerCatalog(models.effectiveConfig()).jev;
  assert.equal(catalog.ready, true);
  assert.equal(catalog.vision, true);
  assert.equal(catalog.nativeVision, true);
  assert.equal(catalog.model, 'bigai/GS1-4B');

  const tested = await models.test({ provider: 'jev', baseUrl, model: 'bigai/GS1-4B', authRequired: false, vision: true, enabled: true });
  assert.equal(tested.ok, true);
  assert.ok(tested.reply.includes('bigai/GS1-4B'));
  assert.equal(requests[0].url, '/v1/systemone');
  assert.equal(requests[0].auth, undefined);

  mode = 'invalid';
  await assert.rejects(
    models.test({ provider: 'jev', baseUrl, model: 'bigai/GS1-4B', authRequired: false, vision: true, enabled: true }),
    { status: 502, code: 'ai_test_failed' },
  );

  models.update({ provider: 'jev', enabled: false });
  assert.equal(providerCatalog(models.effectiveConfig()).jev.ready, false);
});
