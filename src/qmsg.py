"""Qmsg 3 personal notifications. Never log URLs, credentials or upstream text."""
from __future__ import annotations
import json
import re
import time

from core import ApiError, Vault, request_json, valid_sendkey

HOME = 'https://qmsg.zendee.cn/'
BASE = HOME + 'v3/'


class QmsgVault(Vault):
    filename = 'qmsg.dpapi'

    @staticmethod
    def validate(token):
        if (not re.fullmatch(r'[a-zA-Z0-9_-]{8,256}',token) or token.isdecimal() or valid_sendkey(token)):
            raise ValueError('请粘贴 Qmsg酱控制台里的 API Key，不要填网址、QQ 号或微信 SendKey。')


def message_for(event):
    payload = json.loads(event['payload'])
    if payload.get('test'):
        return 'B站开播提醒 · QQ 测试\n收到本条消息，即表示 QQ 提醒已接通。'
    name = str(payload.get('name','')).strip()
    # Only forward a plain display name. Links, IPs and digit strings are
    # prohibited by the shared bot. Do not forward titles or room metadata.
    if not re.fullmatch(r'[\u3400-\u9fffA-Za-z_· \-]{1,60}',name):
        name = '你关注的主播'
    if payload.get('simulation'):
        return '模拟开播测试 · B站开播提醒\n' + name + ' 模拟开播了！'
    return 'B站开播提醒\n' + name + ' 开播了！'


def send_qq(token, event):
    try:
        QmsgVault.validate(token)
    except ValueError:
        return {'status':'failed','error':'QQ 密钥格式不正确，请重新保存。'}
    try:
        response = request_json(BASE+'jsend/'+token,body={'msg':message_for(event)},timeout=10)
    except ApiError as ex:
        if ex.kind=='certificate':
            return {'status':'failed','error':'QQ 证书验证失败，请检查网络与系统时间。'}
        return {'status':'unknown','error':'QQ 连接异常，结果未知，未重复发送。'}
    if response.get('success') is False:
        return {'status':'failed','error':'Qmsg酱拒绝请求，请检查密钥、机器人绑定和发送额度。'}
    receipt = str(response.get('data',''))
    if response.get('success') is not True or not re.fullmatch(r'[0-9]{1,24}',receipt):
        return {'status':'unknown','error':'QQ 返回的消息编号无效，未重复发送。'}
    # A successful submission does not imply a successful QQ delivery.
    for delay in (.7,1.5,3):
        time.sleep(delay)
        try:
            result = request_json(BASE+'msg/status/'+token+'?msgId='+receipt,timeout=4)
        except ApiError:
            break
        if result.get('success') is not True:
            break
        state = str(result.get('data',''))
        if state == '1':
            return {'status':'sent','receipt':receipt}
        if state in ('2','-1'):
            error = 'QQ 内容审核未通过。' if state=='2' else 'QQ 发送失败，请检查机器人好友及绑定状态。'
            return {'status':'failed','receipt':receipt,'error':error}
        if state != '0':
            break
    return {'status':'submitted','receipt':receipt,'error':'Qmsg酱已受理，暂未确认发送结果，请查看 QQ。'}

