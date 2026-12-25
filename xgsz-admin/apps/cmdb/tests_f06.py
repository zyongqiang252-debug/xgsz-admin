#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""F06 回归测试：禁止修改 CMDB 资产主键与重复主键创建校验。"""

from django.test import TestCase
from rest_framework.test import APIClient

from apps.account.models import User
from apps.cmdb.models import Server


class CmdbPrimaryKeyProtectionTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='cmdb_pk_admin',
            password='test-pass-123',
            name='资产超管',
            mobile='13800001001',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        self.srv = Server.objects.create(
            instance_id='i-orig-001',
            hostname='node-orig-01',
            private_ip='10.0.1.10',
            owner='张三',
            cpu=16,
            memory=64,
        )

    def test_asset_detail_put_rejects_modifying_instance_id(self):
        resp = self.client.put(
            '/api/cmdb/v1/asset/server/%s' % self.srv.instance_id,
            {'instance_id': 'i-hacked-999', 'hostname': 'node-hacked'},
            format='json',
        )
        body = resp.json()
        self.assertEqual(body['errcode'], 400)
        self.assertIn('instance_id', body['errmsg'])
        self.assertTrue(Server.objects.filter(instance_id='i-orig-001').exists())
        self.assertFalse(Server.objects.filter(instance_id='i-hacked-999').exists())
        self.srv.refresh_from_db()
        self.assertEqual(self.srv.hostname, 'node-orig-01')

    def test_asset_detail_put_allows_same_instance_id_update(self):
        resp = self.client.put(
            '/api/cmdb/v1/asset/server/%s' % self.srv.instance_id,
            {'instance_id': 'i-orig-001', 'hostname': 'node-updated-01', 'owner': '李四'},
            format='json',
        )
        body = resp.json()
        self.assertEqual(body['errcode'], 0)
        self.srv.refresh_from_db()
        self.assertEqual(self.srv.hostname, 'node-updated-01')
        self.assertEqual(self.srv.owner, '李四')

    def test_create_duplicate_instance_id_returns_400(self):
        resp = self.client.post(
            '/api/cmdb/v1/asset',
            {'asset_type': 'server', 'instance_id': 'i-orig-001', 'hostname': 'dup-host'},
            format='json',
        )
        body = resp.json()
        self.assertEqual(body['errcode'], 400)
        self.assertIn('已存在', body['errmsg'])
        self.assertEqual(Server.objects.filter(instance_id='i-orig-001').count(), 1)

    def test_import_duplicate_instance_id_reports_error(self):
        resp = self.client.post(
            '/api/cmdb/v1/asset/import',
            {'assets': [{'asset_type': 'server', 'instance_id': 'i-orig-001', 'hostname': 'dup-import'}]},
            format='json',
        )
        body = resp.json()
        self.assertEqual(body['errcode'], 400)
        self.assertEqual(body['data']['created'], 0)
        self.assertTrue(len(body['data']['errors']) >= 1)

    def test_legacy_server_detail_view_rejects_modifying_instance_id(self):
        resp = self.client.patch(
            '/api/cmdb/v1/server/%s' % self.srv.instance_id,
            {'instance_id': 'i-new-999', 'hostname': 'new-host'},
            format='json',
        )
        self.assertEqual(resp.status_code, 400)
        self.srv.refresh_from_db()
        self.assertEqual(self.srv.instance_id, 'i-orig-001')
        self.assertEqual(self.srv.hostname, 'node-orig-01')

        resp_ok = self.client.patch(
            '/api/cmdb/v1/server/%s' % self.srv.instance_id,
            {'instance_id': 'i-orig-001', 'hostname': 'patched-host'},
            format='json',
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.srv.refresh_from_db()
        self.assertEqual(self.srv.hostname, 'patched-host')
