#!/bin/env python3
# -*- coding: utf-8 -*-

# Copyright: (c) SmallFlyingPigs Organization. https://github.com/small-flying-pigs
# Copyright: (c) <pigs@dnsjia.com>
# Released under the AGPL-3.0 License.


"""
# @File  : webssh.py
# @Author: 往事随风
# @Email: gujiwork@outlook.com
# @Date  : 2021/4/30
# @Desc  :
"""

import logging
import time
from threading import Thread
from threading import Event

from channels.exceptions import StopConsumer
from channels.generic.websocket import WebsocketConsumer

from apps.account.models import User
from controller.kube_pod_exec import KubeApi

logger = logging.getLogger('default')


class K8SStreamThread(Thread):
    def __init__(self, websocket, container_stream):
        Thread.__init__(self)
        self.websocket = websocket
        self.stream = container_stream
        self._stop_event = Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        while self.stream.is_open():
            time.sleep(0.1)
            if not self.stream.is_open():
                self.websocket.close()
            try:
                if self.stream.peek_stdout():
                    stdout = self.stream.read_stdout()
                    self.websocket.send(stdout)
                if self.stream.peek_stderr():
                    stderr = self.stream.read_stderr()
                    self.websocket.send(stderr)
            except Exception as err:
                self.stream.write_stdin('exit\r')
                self.stream.close()
                self.websocket.close()

        else:
            # self.websocket.send('\n由于长时间没有操作，连接已断开!', close=True)
            # self.stream.write_stdin('exit\r')
            self.stream.close()
            self.stop()
            self.websocket.close()
            # print("websocket连接关闭了哦")
            # print("stream连接关闭了哦")
            # self.websocket.close()


class SSHConsumer(WebsocketConsumer):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.namespace = ''
        self.name = ''
        self.cols = ''
        self.rows = ''
        self.stream = None
        self.kub_stream = None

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

        logger.info(self.scope["url_route"])
        kwargs = self.scope["url_route"]["kwargs"]
        self.namespace = kwargs["ns"]
        self.name = kwargs["pod_name"]
        self.cols = kwargs["cols"]
        self.rows = kwargs["rows"]
        self.stream = KubeApi(self.name, self.namespace).pod_exec(self.cols, self.rows)
        # kube exec
        self.kub_stream = K8SStreamThread(self, self.stream)
        self.kub_stream.setDaemon(True)
        self.kub_stream.start()
        self.accept()

    def _cleanup_streams(self):
        if self.stream is not None:
            try:
                self.stream.write_stdin('exit\r')
            except Exception:
                pass
            try:
                self.stream.close()
            except Exception:
                pass
        if self.kub_stream is not None:
            try:
                self.kub_stream.stop()
            except Exception:
                pass

    def disconnect(self, close_code):
        try:
            self._cleanup_streams()
            self.close()
        finally:
            raise StopConsumer()

    def receive(self, text_data=None, bytes_data=None):
        try:
            self.stream.write_stdin(text_data)
        except Exception:
            self._cleanup_streams()
            self.close()

    def check_permissions(self):
        self.send(text_data='您无权限访问, 请联系运维人员！\n')
        self._cleanup_streams()
        self.close()
        return False

    def websocket_disconnect(self, message):
        """
        客户端主动断开了连接
        :param message:
        :return:
        """
        try:
            self._cleanup_streams()
            self.close()
        finally:
            raise StopConsumer()

