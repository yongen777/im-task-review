import json

import pytest

from app.channels.zdxlz_contacts import DirectoryPaginationError, ZdxlzContacts
from app.portal import PortalService
from test_20261117_manual_mark_submitted import PHONE, ctx


def get(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def collect(client, path, field, key, size, **params):
    page, values = 1, []
    while True:
        result = get(client, path, page=page, size=size, **params)
        assert result['page'] == page and len(result[field]) <= size
        values.extend(row[key] for row in result[field])
        if not result['has_more']:
            assert len(values) == len(set(values)) == result['total']
            return values
        assert result[field]
        page += 1


def add_templates(store, templates):
    store.conn.executemany(
        'INSERT INTO task_template(template_id, name, kind, role_ids, text_tpl, period, enabled, need_review, '
        'created_by, created_at, updated_at, owner_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        [(tid, label, kind, json.dumps([role]), detail, 'day', enabled, review, 'test',
          '2026-11-17 09:00:00', '2026-11-17 09:00:00', owner) for tid, label, kind, role, detail, enabled, review, owner in templates],
    )


def test_template_pages_and_name_picker_search_all_matching_rows(ctx):
    store, _, _, _, owner, sub, base, _ = ctx
    other_id, _ = sub('pagination_template_other')
    role = base['role_ids'][0]
    own = base['owner_id']
    foreign = store.create_role('外国角色', owner_id=other_id)['role_id']
    wecom = store.create_role('企微角色', platform='wecom', owner_id=own)['role_id']
    add_templates(store, [(f't_page_{i:03d}', f'任务 {i:03d}', 'image' if i == 0 else 'form', role,
                           '特色查询内容' if i == 0 else '内容', i != 0, 0, own) for i in range(210)] + [
        ('t_page_notice', '任务通知', 'notice', role, '正文', 1, 0, own),
        ('t_page_other', '任务 000 隔离', 'form', foreign, '特色查询内容', 1, 0, other_id),
        ('t_page_wecom', '任务 000 企微', 'form', wecom, '特色查询内容', 1, 0, own),
    ])
    store.conn.execute('UPDATE task_template SET role_ids=? WHERE template_id=?', (role + ',r_abc', 't_page_000'))
    path = '/api/admin/templates'
    filters = {'platform': 'zdxlz', 'owner_id': other_id, 'kind': 'upload', 'role_id': role}
    expected = {base['template_id']} | {f't_page_{i:03d}' for i in range(210)}
    assert set(collect(owner, path, 'items', 'template_id', 100, **filters)) == expected
    assert [row['template_id'] for row in get(owner, path, q='特色查询内容', **filters)['items']] == ['t_page_000']
    assert get(owner, path, q='代交组', size=1, **filters)['total'] == 211
    options = get(owner, path, names_only=1, q='任务 000', **filters)
    assert options['items'] == [{'template_id': 't_page_000', 'name': '任务 000', 'kind': 'image'}]
    assert set(collect(owner, path, 'items', 'template_id', 80, names_only=1, **filters)) == expected
    counts = get(owner, path, names_only=1, platform='zdxlz', size=1)
    assert counts['total'] == 212 and counts['enabled_total'] == 211


def test_member_pool_and_both_candidate_lists_are_pageable_and_scoped(ctx):
    store, _, _, admin, owner, sub, base, _ = ctx
    foreign_owner, outsider = sub('pagination_member_other')
    own, role = base['owner_id'], base['role_ids'][0]
    other_role = store.create_role('隔离组', platform='wecom', owner_id=foreign_owner)['role_id']
    phones = [f'1375000{i:04d}' for i in range(2665)]
    tail, foreign = phones[-1], '13760000000'
    store.conn.executemany(
        "INSERT INTO member(role_id, phone, name, dept, enabled, source, created_at, owner_id) "
        "VALUES (?, ?, ?, '', 1, 'manual', ?, ?)",
        [(role, phone, 'ZZ 尾页成员' if phone == tail else 'AA 候选成员', store.now_str(), own) for phone in phones]
        + [(other_role, foreign, '隔离成员', store.now_str(), foreign_owner)],
    )
    store.conn.executemany(
        'INSERT INTO delivery_target(platform,phone,external_id,activated_at,last_event_at) VALUES (?,?,?,?,?)',
        [('zdxlz', phone, phone, store.now_str(), store.now_str()) for phone in phones]
        + [('wecom', foreign, foreign, store.now_str(), store.now_str())],
    )
    pool = '/api/admin/member-pool'
    activated = '/api/admin/global-activated-members'
    candidates = '/api/admin/portal-grant-candidates'
    expected = {*phones, PHONE}
    assert set(collect(admin, pool, 'items', 'phone', 200, platform='zdxlz')) == expected
    assert get(admin, pool, q='尾页成员', platform='zdxlz')['items'][0]['phone'] == tail
    assert get(admin, pool, q=foreign, platform='zdxlz')['total'] == 0
    assert owner.get(pool).status_code == 403
    assert set(collect(owner, activated, 'items', 'phone', 200, platform='zdxlz', role_id=role)) == expected
    assert get(owner, activated, q='尾页成员', role_id=role)['items'][0]['in_role']
    assert get(owner, activated, q=foreign, platform='zdxlz')['total'] == 0
    assert outsider.get(activated, params={'role_id': role}).status_code == 403
    assert get(owner, candidates, platform='zdxlz', size=20, page=2)['has_more']
    assert set(collect(owner, candidates, 'members', 'phone', 50, platform='zdxlz')) == expected
    assert get(owner, candidates, platform='zdxlz', q='尾页成员')['members'][0]['phone'] == tail
    assert get(outsider, candidates, platform='zdxlz', q=tail)['total'] == 0
    assert admin.get(candidates).status_code == 403


def test_pending_reviews_and_h5_history_reach_older_rows(ctx):
    store, _, _, admin, owner, sub, base, _ = ctx
    own, role, tid = base['owner_id'], base['role_ids'][0], base['template_id']
    other, _ = sub('pagination_review_other')
    foreign_role = store.create_role('隔离待审', owner_id=other)['role_id']
    add_templates(store, [('t_review_old', '很早以前的上报', 'form', role, '内容', 1, 1, own),
                          ('t_review_other', '很早以前的上报', 'form', foreign_role, '内容', 1, 1, other)])
    store.conn.execute('UPDATE task_template SET need_review=1 WHERE template_id=?', (tid,))
    recent, old = '2026-11-17 09:00:00', '2026-07-01 09:00:00'
    store.conn.executemany(
        "INSERT INTO task_instance(template_id,phone,name_snap,period_key,status,deadline_at,owner_id,created_at,submitted_at) "
        "VALUES (?,?,?,?,'submitted',?,?,?,?)",
        [(tid, PHONE, '同秒提交', f'2026-11-17#batch-{i:03d}', '2026-11-17 18:00:00', own, recent, recent)
         for i in range(105)] + [('t_review_old', PHONE, '历史待审', '2026-07-01', old, own, old, old),
                                ('t_review_other', PHONE, '隔离待审', '2026-07-01', old, other, old, old)],
    )
    path = '/api/admin/instances/pending-reviews'
    assert get(owner, path, platform='zdxlz')['total'] == 105
    assert len(collect(owner, path, 'submitted', 'id', 40, all_dates=1, owner_id=other, platform='zdxlz')) == 106
    old_review = get(owner, path, all_dates=1, q='历史待审')['submitted'][0]
    assert old_review['submitted_at'] == old
    assert get(admin, path, all_dates=1, q='很早以前', owner_id=other)['total'] == 1
    store.conn.execute(
        "INSERT INTO submission(instance_id,source,status,created_at) SELECT id,'user','submitted',submitted_at "
        "FROM task_instance WHERE owner_id=? AND status='submitted'", (own,),
    )
    token = PortalService(store).issue(phone=PHONE, platform='zdxlz')
    headers = {'Authorization': 'Bearer ' + token}
    def history(**data):
        result = owner.post('/api/h5/portal/history', headers=headers, json=data)
        assert result.status_code == 200, result.text
        return result.json()
    first = history()
    assert len(first['items']) == 30 and first['has_more']
    assert old_review['id'] not in {row['id'] for row in first['items']}
    assert [row['id'] for row in history(q='很早以前')['items']] == [old_review['id']]
    assert history(q='很早以前', date='2026-11-17')['items'] == []


def test_data_snapshots_report_complete_totals(ctx):
    store, _, _, _, owner, _, tpl, _ = ctx
    tid = tpl['template_id']
    stamp = '2026-11-10 08:00:00'
    store.conn.executemany(
        "INSERT INTO data_snapshot(source_key,period_key,values_json,updated_at) VALUES (?,?,'{}',?)",
        [(tid, f'test-{i:03d}', stamp) for i in range(205)] + [('outside-scope', 'test-123', stamp)],
    )
    api = '/api/admin/data-snapshots'
    assert len(collect(owner, api, 'items', 'period_key', 200, source_key=tid)) == 205
    assert get(owner, api, source_key='outside')['total'] == 0


def test_retired_statistics_routes_return_404_and_current_panel_still_works(ctx):
    _, _, _, admin, owner, _, tpl, instance = ctx
    params = {'template_id': tpl['template_id'], 'period_key': instance['period_key'], 'platform': 'zdxlz'}
    for client in (owner, admin):
        for path in ('/api/admin/stats/dashboard', '/api/admin/stats/roster'):
            response = client.get(path, params=params)
            assert response.status_code == 404, response.text
    tasks = get(owner, '/api/admin/stats-panel/tasks', platform='zdxlz')['items']
    assert {task['template_id'] for task in tasks} == {tpl['template_id']}
    assert get(owner, '/api/admin/stats-panel/overview', **params)['mode'] == 'periodic'
    assert get(owner, '/api/admin/stats', **params)['stats']['total'] == 1


@pytest.mark.parametrize('broken_page', [None, 51])
def test_directory_consumes_pages_after_50_and_rejects_partial_results(monkeypatch, broken_page):
    contacts = ZdxlzContacts.__new__(ZdxlzContacts)
    def response(_path, payload):
        page = payload['page_num']
        if page == broken_page:
            return None
        return {'total_pages': 52, 'users': [{'name': f'Member {page}', 'phone': f'1378000{page:04d}',
                                               'union_id': f'user-{page}'}],
                'departments': [{'dept_id': str(page), 'name': f'Department {page}', 'index': page}]}
    monkeypatch.setattr(contacts, '_call', response)
    if broken_page:
        with pytest.raises(DirectoryPaginationError):
            contacts.department_children('department')
        with pytest.raises(DirectoryPaginationError):
            contacts.dept_users_all('department')
    else:
        assert contacts.department_children('department')[-1]['dept_id'] == '52'
        assert contacts.dept_users_all('department')[-1]['phone'] == '13780000052'
