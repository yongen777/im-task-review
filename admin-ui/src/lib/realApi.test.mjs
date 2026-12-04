import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  ApiRequestError, getCsrfToken, realApi, registerOnUnauthorized, requestBlob, requestJson, setCsrfToken,
} from './realApi.ts';

for (const query of ['skip_completed=1', 'confirmed=1&skip_completed=0']) {
  test('手动推送透传附加提醒 · ' + query, async (t) => {
    const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ ok: true, queued: true }));
    const path = '/api/admin/templates/test-template/push-now?' + query;
    const body = { push_note: '请在截止前提交 {姓名}' };

    assert.deepEqual(await realApi('POST', path, body), { ok: true, queued: true });
    assert.equal(fetch.mock.callCount(), 1);
    const [url, request] = fetch.mock.calls[0].arguments;
    assert.equal(url, path);
    assert.equal(request.method, 'POST');
    assert.deepEqual(JSON.parse(request.body), body);
  });
}

test('修改模板仍使用原字段映射', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ ok: true }));
  await realApi('PUT', '/api/admin/templates/test-template', { name: '模板', kind: 'upload', role_id: 'role-a' });
  const [, request] = fetch.mock.calls[0].arguments;
  assert.deepEqual(JSON.parse(request.body), { name: '模板', role_ids: ['role-a'], kind: 'form' });
});

test('表单上传自动带会话与 CSRF，保留服务端校验明细', async (t) => {
  const issues = [{ row: 2, reason: '缺少必填项' }];
  const fetch = t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ ok: false, message: '校验失败', issues }, { status: 400 }));
  const body = new FormData();
  body.append('file', new Blob(['id']), 'sample.csv');
  setCsrfToken('csrf-test');
  t.after(() => setCsrfToken(''));

  await assert.rejects(requestJson('/validate', { method: 'POST', body }), error => {
    assert.ok(error instanceof ApiRequestError);
    assert.deepEqual(error.issues, issues);
    return true;
  });
  const [, init] = fetch.mock.calls[0].arguments;
  assert.equal(init.credentials, 'include');
  assert.equal(init.headers.get('X-CSRF-Token'), 'csrf-test');
  assert.equal(init.headers.has('Content-Type'), false);
  assert.equal(init.body, body);
});

test('下载携带响应头，JSON 和文件请求都能识别 HTML 网关错误', async (t) => {
  t.mock.method(globalThis, 'fetch', async url => url === '/export'
    ? new Response('test-data', { headers: { 'Content-Disposition': 'attachment; filename=test.csv' } })
    : new Response('<html>Gateway error</html>', {
        status: url === '/502' ? 502 : 504, headers: { 'Content-Type': 'text/html' },
      }));
  const { blob, headers } = await requestBlob('/export');
  assert.equal(await blob.text(), 'test-data');
  assert.equal(headers.get('Content-Disposition'), 'attachment; filename=test.csv');
  for (const url of ['/502', '/504']) {
    await assert.rejects(requestJson(url), /服务暂时无法响应/);
    await assert.rejects(requestBlob(url), /服务暂时无法响应/);
  }
});

test('HTML 401 清除 CSRF 并通知登录路由，密码错误保留原提示', async (t) => {
  t.mock.method(globalThis, 'fetch', async url => url === '/api/admin/login'
    ? Response.json({ code: 'BAD_CREDENTIALS' }, { status: 401 })
    : new Response('<html>Unauthorized</html>', { status: 401 }));
  const unauthorized = t.mock.fn();
  t.after(registerOnUnauthorized(unauthorized));
  t.after(() => setCsrfToken(''));
  setCsrfToken('csrf-test');

  await assert.rejects(realApi('POST', '/api/admin/login', {}), /INVALID_CREDENTIALS/);
  assert.equal(unauthorized.mock.callCount(), 0);
  assert.equal(getCsrfToken(), 'csrf-test');
  await assert.rejects(requestBlob('/expired'), /UNAUTHORIZED/);
  assert.equal(unauthorized.mock.callCount(), 1);
  assert.equal(getCsrfToken(), '');
});

test('请求超时时间覆盖响应体读取，也支持调用方提前取消', async (t) => {
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => new Response(new ReadableStream({
    start(stream) {
      if (signal.aborted) stream.error(signal.reason);
      else signal.addEventListener('abort', () => stream.error(signal.reason), { once: true });
    },
  })));
  await assert.rejects(requestJson('/slow', { timeoutMs: 5 }), /请求超时/);
  const controller = new AbortController();
  const cancelled = requestBlob('/slow', { timeoutMs: 1000, signal: controller.signal });
  controller.abort();
  await assert.rejects(cancelled, { name: 'AbortError' });
});

test('通道连通性检查可读取成功响应中的业务失败', async (t) => {
  const result = { ok: false, detail: '通道连接失败' };
  t.mock.method(globalThis, 'fetch', async () => Response.json(result));
  await assert.rejects(requestJson('/channel-test'), ApiRequestError);
  assert.deepEqual(await requestJson('/channel-test', { acceptFalse: true }), result);
});
