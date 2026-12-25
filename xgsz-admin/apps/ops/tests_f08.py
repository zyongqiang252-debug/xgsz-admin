#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""F01 + F08 + F09 回归测试：发布单归属隔离、并发互斥锁、崩溃恢复、目标核验与零副本缩容。"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.account.models import User
from apps.k8s.models import UserClusterScope
from apps.ops import k8s_release
from apps.ops.models import ReleaseOrder, WorkloadReleaseLock


class ReleaseLockAndIsolationTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='ops_admin', password='test-pass-123', name='发布超管', mobile='13800003001'
        )
        self.lead_a = User.objects.create_user(
            username='lead_a', password='test-pass-123', name='主管甲', role='lead',
            department='算法部', mobile='13800003002',
        )
        self.lead_empty = User.objects.create_user(
            username='lead_empty', password='test-pass-123', name='空部门主管', role='lead',
            department='', mobile='13800003003',
        )
        self.eng_a = User.objects.create_user(
            username='ops_eng_a', password='test-pass-123', name='工程师甲', role='engineer',
            department='算法部', mobile='13800003004',
        )
        self.eng_b = User.objects.create_user(
            username='ops_eng_b', password='test-pass-123', name='工程师乙', role='engineer',
            department='运维部', mobile='13800003005',
        )
        UserClusterScope.objects.create(
            user=self.eng_a, cluster='kind', namespace='ns-a', allow_release=True
        )
        UserClusterScope.objects.create(
            user=self.lead_a, cluster='kind', namespace='ns-a', allow_release=True
        )

    def _client(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    # ---------- F01: 发布单隔离 ----------
    def test_f01_release_isolation_by_user_fk_and_department(self):
        r_a = ReleaseOrder.objects.create(
            release_no='REL-A1', app_name='app-a', namespace='ns-a', cluster='kind',
            image='nginx:1', creator='工程师甲', creator_user=self.eng_a, status='APPROVED',
        )
        r_b = ReleaseOrder.objects.create(
            release_no='REL-B1', app_name='app-b', namespace='ns-b', cluster='kind',
            image='nginx:1', creator='工程师乙', creator_user=self.eng_b, status='APPROVED',
        )
        # 工程师改名与乙同名，仍只能看到自己的单
        self.eng_a.name = '工程师乙'
        self.eng_a.save()

        with patch('utils.permissions.MyPermission.has_permission', return_value=True):
            res_eng = self._client(self.eng_a).get('/api/ops/v1/release').json()['data']['results']
            self.assertEqual([x['id'] for x in res_eng], [r_a.id])

            # lead_a 按 creator_user__department='算法部' 只看到算法部的单
            res_lead = self._client(self.lead_a).get('/api/ops/v1/release').json()['data']['results']
            self.assertEqual([x['id'] for x in res_lead], [r_a.id])

            # 空部门 lead 只看自己创建的
            res_empty = self._client(self.lead_empty).get('/api/ops/v1/release').json()['data']['results']
            self.assertEqual(res_empty, [])

    # ---------- F09: 发布命名空间授权 ----------
    def test_f09_unauthorized_engineer_cannot_create_or_execute_release(self):
        c_b = self._client(self.eng_b)
        with patch('utils.permissions.MyPermission.has_permission', return_value=True):
            resp = c_b.post('/api/ops/v1/release', {
                'app_name': 'app-unauth', 'cluster': 'kind', 'namespace': 'default', 'image': 'nginx:1',
            }, format='json').json()
            self.assertEqual(resp['errcode'], 403)

            r = ReleaseOrder.objects.create(
                release_no='REL-UNAUTH', app_name='app-unauth', namespace='default', cluster='kind',
                image='nginx:1', creator='工程师乙', creator_user=self.eng_b, status='APPROVED',
            )
            resp_exec = c_b.post('/api/ops/v1/release/%s/execute' % r.id, {}, format='json').json()
            self.assertEqual(resp_exec['errcode'], 403)

    # ---------- F08: 并发抢锁 / 过期恢复 / op_id 条件写回 ----------
    @patch('apps.ops.views.k8s_release.rollout')
    def test_f08_concurrent_workload_lock_returns_409(self, mock_rollout):
        r1 = ReleaseOrder.objects.create(
            release_no='REL-LOCK-1', app_name='svc-demo', namespace='default', cluster='kind',
            image='nginx:1', status='RELEASING', active_op_id='op-running-1', k8s_deployment='svc-demo',
        )
        WorkloadReleaseLock.objects.create(
            cluster='kind', namespace='default', deployment='svc-demo',
            release_order=r1, op_id='op-running-1', action='execute',
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        r2 = ReleaseOrder.objects.create(
            release_no='REL-LOCK-2', app_name='svc-demo', namespace='default', cluster='kind',
            image='nginx:2', status='APPROVED', k8s_deployment='svc-demo',
        )
        resp = self._client(self.admin).post('/api/ops/v1/release/%s/execute' % r2.id, {}, format='json').json()
        self.assertEqual(resp['errcode'], 409)
        mock_rollout.assert_not_called()
        r2.refresh_from_db()
        self.assertEqual(r2.status, 'APPROVED')
        self.assertIsNone(r2.active_op_id)

    @patch('apps.ops.views.k8s_release.rollout')
    def test_f08_expired_lock_recovers_stale_order_and_allows_new_execute(self, mock_rollout):
        mock_rollout.return_value = {
            'ok': True, 'healthy': True, 'message': 'ok', 'deployment_name': 'svc-demo',
            'duration_ms': 100, 'comparison': {}, 'pods': [], 'deployment': {},
        }
        r_stale = ReleaseOrder.objects.create(
            release_no='REL-STALE-1', app_name='svc-demo', namespace='default', cluster='kind',
            image='nginx:1', status='RELEASING', active_op_id='op-stale-1', k8s_deployment='svc-demo',
        )
        WorkloadReleaseLock.objects.create(
            cluster='kind', namespace='default', deployment='svc-demo',
            release_order=r_stale, op_id='op-stale-1', action='execute',
            expires_at=timezone.now() - timedelta(seconds=5),
        )
        r_new = ReleaseOrder.objects.create(
            release_no='REL-NEW-1', app_name='svc-demo', namespace='default', cluster='kind',
            image='nginx:2', status='APPROVED', k8s_deployment='svc-demo',
        )
        resp = self._client(self.admin).post('/api/ops/v1/release/%s/execute' % r_new.id, {}, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        r_stale.refresh_from_db()
        self.assertEqual(r_stale.status, 'FAILED')
        self.assertIsNone(r_stale.active_op_id)
        r_new.refresh_from_db()
        self.assertEqual(r_new.status, 'RELEASED')
        self.assertIsNone(r_new.active_op_id)
        self.assertFalse(WorkloadReleaseLock.objects.filter(cluster='kind', namespace='default', deployment='svc-demo').exists())

    @patch('apps.ops.views.k8s_release.rollout')
    def test_f08_stale_op_id_cannot_overwrite_taken_over_order(self, mock_rollout):
        r = ReleaseOrder.objects.create(
            release_no='REL-RACE-1', app_name='svc-race', namespace='default', cluster='kind',
            image='nginx:2', status='APPROVED', k8s_deployment='svc-race',
        )

        def simulate_takeover(order):
            # 模拟中途超时恢复：清掉当前 op_id 并标为 FAILED
            ReleaseOrder.objects.filter(id=order.id).update(status='FAILED', active_op_id=None)
            return {'ok': True, 'healthy': True, 'message': 'late ok', 'deployment_name': 'svc-race',
                    'duration_ms': 50, 'comparison': {}, 'pods': [], 'deployment': {}}

        mock_rollout.side_effect = simulate_takeover
        resp = self._client(self.admin).post('/api/ops/v1/release/%s/execute' % r.id, {}, format='json').json()
        self.assertEqual(resp['errcode'], 409)
        r.refresh_from_db()
        self.assertEqual(r.status, 'FAILED')

    # ---------- F08: wait_for_rollout op-id 篡改检测 & 零副本 ----------
    @patch('apps.ops.k8s_release.list_pods', return_value=[])
    @patch('apps.ops.k8s_release._apps_api')
    def test_f08_wait_for_rollout_aborts_when_op_id_tampered(self, apps_f, _pods):
        order = ReleaseOrder(
            release_no='REL-OP-1', app_name='svc-op', namespace='default', cluster='kind',
            image='nginx:2', replicas=1, active_op_id='op-mine',
        )
        dep_init = SimpleNamespace(
            metadata=SimpleNamespace(name='svc-op', namespace='default', generation=2,
                                     annotations={'xgsz.io/op-id': 'op-mine'}),
            spec=SimpleNamespace(replicas=1, strategy=None,
                                 template=SimpleNamespace(spec=SimpleNamespace(containers=[
                                     SimpleNamespace(name='svc-op', image='nginx:2')
                                 ]))),
            status=SimpleNamespace(ready_replicas=0, updated_replicas=0, available_replicas=0,
                                   unavailable_replicas=1, observed_generation=1, conditions=[]),
        )
        dep_hijacked = SimpleNamespace(
            metadata=SimpleNamespace(name='svc-op', namespace='default', generation=3,
                                     annotations={'xgsz.io/op-id': 'op-other'}),
            spec=dep_init.spec,
            status=SimpleNamespace(ready_replicas=1, updated_replicas=1, available_replicas=1,
                                   unavailable_replicas=0, observed_generation=3, conditions=[]),
        )
        apps_f.return_value = SimpleNamespace(read_namespaced_deployment=lambda name, namespace: dep_hijacked)
        detail = k8s_release.wait_for_rollout(
            order, dep_init, timeout=5, expected_image='nginx:2', expected_op_id='op-mine', min_generation=2
        )
        self.assertFalse(detail['healthy'])
        self.assertIn('其他发布操作修改', detail['message'])

    @patch('apps.ops.k8s_release.list_pods', return_value=[])
    @patch('apps.ops.k8s_release._apps_api')
    def test_f08_zero_replicas_preserved_and_verified(self, apps_f, _pods):
        resp = self._client(self.admin).post('/api/ops/v1/release', {
            'app_name': 'svc-zero', 'cluster': 'kind', 'namespace': 'default',
            'image': 'nginx:1', 'replicas': 0,
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        order = ReleaseOrder.objects.get(id=resp['data']['id'])
        self.assertEqual(order.replicas, 0)
        body = k8s_release._build_deployment(order)
        self.assertEqual(body['spec']['replicas'], 0)

        dep_zero = SimpleNamespace(
            metadata=SimpleNamespace(name='svc-zero', namespace='default', generation=2, annotations={}),
            spec=SimpleNamespace(replicas=0, strategy=None,
                                 template=SimpleNamespace(spec=SimpleNamespace(containers=[
                                     SimpleNamespace(name='svc-zero', image='nginx:1')
                                 ]))),
            status=SimpleNamespace(ready_replicas=0, updated_replicas=0, available_replicas=0,
                                   unavailable_replicas=0, observed_generation=2, conditions=[]),
        )
        apps_f.return_value = SimpleNamespace(read_namespaced_deployment=lambda name, namespace: dep_zero)
        detail = k8s_release.wait_for_rollout(order, dep_zero, timeout=5, min_generation=2)
        self.assertTrue(detail['healthy'])
        self.assertIn('缩容至 0', detail['message'])
