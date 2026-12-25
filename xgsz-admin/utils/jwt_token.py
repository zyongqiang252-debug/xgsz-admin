#!/bin/env python3
# -*- coding: utf-8 -*-

# Copyright: (c) SmallFlyingPigs Organization. https://github.com/small-flying-pigs
# Copyright: (c) <pigs@dnsjia.com>
# Released under the AGPL-3.0 License.


"""
# @File  : jwt_token.py
# @Author: 风哥
# @Email: gujiwork@outlook.com
# @Date  : 2020/12/1
# @Desc  :
"""

import datetime
import logging

import jwt
from jwt import exceptions
from django.conf import settings

logger = logging.getLogger('default')


def create_token(payload, timeout=20):
    """
    :param payload:  例如：{'uid': 1, 'username': 'xiaoming', 'tv': 1}用户信息
    :param timeout: token的过期时间，默认20分钟
    :return: token
    """
    headers = {
        'typ': 'jwt',
        'alg': 'HS256'
    }
    data = dict(payload)
    logger.info('开始创建Token: uid=%s, username=%s', data.get('uid'), data.get('username'))
    data['exp'] = datetime.datetime.utcnow() + datetime.timedelta(minutes=timeout)
    token = jwt.encode(payload=data, key=settings.SECRET_KEY, algorithm='HS256', headers=headers)
    if isinstance(token, bytes):
        token = token.decode('utf-8')
    return token


def issue_user_token(user, timeout=1440):
    """为用户签发包含令牌版本的瘦载荷 JWT。"""
    payload = {
        'uid': user.id,
        'username': user.username,
        'tv': int(getattr(user, 'token_version', 1) or 1),
    }
    return create_token(payload, timeout=timeout)


def parse_payload(token):
    """
    对token进行和发行校验并获取payload
    :param token: token
    :return: 用户信息
    """
    result = {'status': False, 'data': None, 'errmsg': None}
    try:
        verified_payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            verify=True,
            algorithms=['HS256'],
            options={'verify_exp': True, 'require_exp': True},
        )
        result['status'] = True
        result['data'] = verified_payload
    except exceptions.ExpiredSignatureError:
        result['errmsg'] = 'token已失效'
    except jwt.DecodeError:
        result['errmsg'] = 'token认证失败'
    except jwt.InvalidTokenError:
        result['errmsg'] = '非法的token'
    return result
