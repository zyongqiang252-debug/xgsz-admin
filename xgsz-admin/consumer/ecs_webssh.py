#!/bin/env python3
# -*- coding: utf-8 -*-

# Copyright: (c) SmallFlyingPigs Organization. https://github.com/small-flying-pigs
# Copyright: (c) <pigs@dnsjia.com>
# Released under the AGPL-3.0 License.


"""
# @File  : ecs_webssh.py
# @Author: 风哥
# @Email: gujiwork@outlook.com
# @Date  : 2021/5/11
# @Desc  :
"""

import json
from threading import Thread

import paramiko
from paramiko.client import SSHClient, AutoAddPolicy
from paramiko.config import SSH_PORT
from paramiko.rsakey import RSAKey
from paramiko.ssh_exception import AuthenticationException
from io import StringIO
from channels.generic.websocket import WebsocketConsumer

from apps.account.models import User
from apps.cmdb.models import Server
from apps.cmdb.models import EcsAuthSSH


class SSH(object):
    def __init__(self, hostname, port=SSH_PORT, username='root', pkey=None, password=None, connect_timeout=10):
        if pkey is None and password is None:
            raise Exception('public key and password must have one is not None')
        self.client = None
        self.arguments = {
            'hostname': hostname,
            'port': port,
            'username': username,
            'password': password,
            'pkey': RSAKey.from_private_key(StringIO(pkey)) if isinstance(pkey, str) else pkey,
            'timeout': connect_timeout,
        }

    def get_client(self):
        if self.client is not None:
            return self.client
        self.client = SSHClient()
        self.client.set_missing_host_key_policy(AutoAddPolicy)
        self.client.connect(**self.arguments)
        return self.client

    def __enter__(self):
        if self.client is not None:
            raise RuntimeError('Already connected')
        return self.get_client()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.client.close()
        self.client = None


class EcsSSHConsumer(WebsocketConsumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # self.user = self.scope['user']
        # print(self.scope)
        self.id = None
        # self.id = self.scope['url_route']['kwargs']['ecs_id']
        self.chan = None
        self.ssh = None
        self.width = None
        self.height = None

    def loop_read(self):
        while True:
            data = self.chan.recv(32 * 1024)
            if not data:
                self.close(3333)
                break
            self.send(text_data=data.decode())

    def receive(self, text_data=None, bytes_data=None):
        data = text_data or bytes_data
        if data:
            data = json.loads(data)
            resize = data.get('resize')
            if resize and len(resize) == 2:
                self.chan.resize_pty(*resize)
            else:
                self.chan.send(data['data'])

    def disconnect(self, code):
        if self.chan is not None:
            try:
                self.chan.close()
            except Exception:
                pass
        if self.ssh is not None:
            try:
                self.ssh.close()
            except Exception:
                pass

    def connect(self):
        user_obj = self.scope.get('user')
        if (
            not isinstance(user_obj, User)
            or not getattr(user_obj, 'is_authenticated', False)
            or not user_obj.is_active
            or not user_obj.is_superuser
        ):
            self.close(code=4403)
            return

        kwargs = self.scope.get('url_route', {}).get('kwargs', {})
        self.id = (kwargs.get('ecs_id') or '').strip()
        try:
            self.width = int(kwargs.get('cols'))
            self.height = int(kwargs.get('rows'))
        except (TypeError, ValueError):
            self.close(code=4400)
            return
        if self.width <= 0 or self.height <= 0 or not self.id:
            self.close(code=4400)
            return
        if not Server.objects.filter(pk=self.id).exists():
            self.close(code=4404)
            return

        self.accept()
        self.send(text_data='Connecting ...\r\n')
        self._init()

    def _init(self):
        host = Server.objects.filter(pk=self.id).first()
        if not host:
            self.send(text_data='Unknown host\r\n')
            self.close()
            return
        try:
            ssh_obj = EcsAuthSSH.objects.filter(server_type='linux').first()
            ssh = None
            if ssh_obj is not None:
                if ssh_obj.type == 'password' and self.id:
                    ssh = SSH(hostname=host.private_ip, port=ssh_obj.port, username=ssh_obj.username,
                              password=ssh_obj.password, )
                elif ssh_obj.type == 'key' and self.id:
                    ssh = SSH(hostname=host.private_ip, port=ssh_obj.port, username=ssh_obj.username,
                              pkey=ssh_obj.key, )
            if ssh is None:
                self.close()
                return

            self.ssh = ssh.get_client()
            self.chan = self.ssh.invoke_shell(term='xterm')
            self.chan.transport.set_keepalive(30)
            Thread(target=self.loop_read).start()
        except Exception as e:
            self.send(text_data=f'主机连接失败: {e}\r\n')
            self.close()
            return

    def check_permissions(self):
        self.send(text_data='无权限访问, 请联系运维人员！\n')
        self.close()
        return False
