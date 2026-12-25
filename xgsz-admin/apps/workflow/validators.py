#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务编排与流水线配置严格校验。"""

import json
import re

_INT_STR_RE = re.compile(r'^-?\d+$')


def validate_non_negative_int(val, field_name, min_v=0, max_v=64, default=0):
    """严格校验整数（拒绝 bool、float 与非法字符串），并限制范围"""
    if val is None or val == '':
        return default
    if isinstance(val, bool):
        raise ValueError('%s 必须为整数，不能为布尔值' % field_name)
    if isinstance(val, float):
        raise ValueError('%s 必须为整数' % field_name)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        if not _INT_STR_RE.match(s):
            raise ValueError('%s 必须为整数' % field_name)
        num = int(s)
    elif isinstance(val, int):
        num = val
    else:
        raise ValueError('%s 必须为整数' % field_name)
    if num < min_v or num > max_v:
        raise ValueError('%s 必须在 %d..%d 范围内' % (field_name, min_v, max_v))
    return num


def _parse_json_list(raw_val, label):
    if isinstance(raw_val, str):
        try:
            items = json.loads(raw_val)
        except Exception:
            raise ValueError('%s格式错误，必须为 JSON 数组' % label)
    else:
        items = raw_val
    if not isinstance(items, list):
        raise ValueError('%s格式错误，必须为 JSON 数组' % label)
    if not (1 <= len(items) <= 100):
        raise ValueError('%s不能为空，且最多 100 项' % label)
    return items


def validate_steps(raw_steps):
    """校验任务编排步骤，返回 (规范化 list, JSON 字符串)"""
    steps = _parse_json_list(raw_steps, '步骤配置')
    normalized = []
    for idx, item in enumerate(steps):
        if not isinstance(item, dict):
            raise ValueError('第 %d 步配置必须为对象' % (idx + 1))
        cmd = item.get('command')
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError('第 %d 步 command 必须为非空字符串' % (idx + 1))
        step_out = dict(item)
        raw_name = item.get('name')
        step_out['name'] = (raw_name.strip() if isinstance(raw_name, str) and raw_name.strip()
                            else '步骤%d' % (idx + 1))
        step_out['command'] = cmd.strip()
        step_out['retry'] = validate_non_negative_int(item.get('retry'), 'retry', min_v=0, max_v=10, default=0)
        if 'timeout' in item and item.get('timeout') not in (None, ''):
            step_out['timeout'] = validate_non_negative_int(item.get('timeout'), 'timeout', min_v=1, max_v=86400)
        if 'gpu' in item and item.get('gpu') not in (None, ''):
            step_out['gpu'] = validate_non_negative_int(item.get('gpu'), 'gpu', min_v=0, max_v=64)
        normalized.append(step_out)
    return normalized, json.dumps(normalized, ensure_ascii=False)


def validate_stages(raw_stages):
    """校验 CI/CD 流水线阶段，返回 (规范化 list, JSON 字符串)"""
    stages = _parse_json_list(raw_stages, '阶段配置')
    normalized = []
    for idx, item in enumerate(stages):
        if not isinstance(item, dict):
            raise ValueError('第 %d 阶段配置必须为对象' % (idx + 1))
        cmd = item.get('command')
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError('第 %d 阶段 command 必须为非空字符串' % (idx + 1))
        stage_out = dict(item)
        raw_name = item.get('name')
        stage_out['name'] = (raw_name.strip() if isinstance(raw_name, str) and raw_name.strip()
                             else '阶段%d' % (idx + 1))
        stage_out['command'] = cmd.strip()
        if 'timeout' in item and item.get('timeout') not in (None, ''):
            stage_out['timeout'] = validate_non_negative_int(item.get('timeout'), 'timeout', min_v=1, max_v=86400)
        normalized.append(stage_out)
    return normalized, json.dumps(normalized, ensure_ascii=False)
