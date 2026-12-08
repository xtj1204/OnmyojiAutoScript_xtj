import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict

from filelock import FileLock, Timeout
from pydantic import Field, BaseModel, PrivateAttr, model_validator, model_serializer, ValidationError

from deploy.logger import logger
from tasks.Component.SwitchAccount.switch_account_config import AccountInfo
from tasks.Component.config_base import ConfigBase, DateTime, dynamic_hide
from tasks.Component.config_scheduler import Scheduler
from tasks.WantedQuests.config import CooperationSelectMaskDescription, CooperationSelectMask, CooperationType

# [AI-2026-12-01] 跨实例共享「大号本时间段是否已被邀过」，避免 oas2/oas3 重复邀请同一大号。
# 只有 find_jade_config.share_invite 勾选时才读写；文件与各实例配置同目录。
SHARED_INVITE_DIR = Path.cwd() / 'config'
# [AI-2026-12-03] 后缀必须是 .state：OASX 用 config/*.json 扫描实例列表，
# 用 .json 会被当成第 4 个实例显示成黑屏。内容仍是 json，读写逻辑不变。
SHARED_INVITE_FILE = SHARED_INVITE_DIR / 'find_jade_shared.state'
SHARED_INVITE_LOCK = SHARED_INVITE_DIR / 'find_jade_shared.lock'
# 占位有效期：留足一次邀请（含 5 次重试）的时间，同时保证实例崩溃后不会把大号锁死
SHARED_RESERVE_TTL = 300


def invite_slot_key(dt: datetime) -> tuple:
    """[AI-2026-12-01] 协作的两个时间段：05:00-18:00 白天段，18:00-次日05:00 夜间段。
    凌晨 0-5 点归属前一天的夜间段，否则跨天会被误判成同一段。"""
    if dt.hour < 5:
        return dt.date() - timedelta(days=1), 1
    return dt.date(), 0 if dt.hour < 18 else 1


def _parse_dt(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _read_shared() -> dict:
    """[AI-2026-12-01] 读失败当作空：下次写入会重建文件，不能让一个坏文件把任务带崩。"""
    try:
        if not SHARED_INVITE_FILE.exists():
            return {}
        return json.loads(SHARED_INVITE_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        logger.warning('共享邀请文件读取失败，本轮按不共享处理: %s', SHARED_INVITE_FILE)
        return {}


def _write_shared(data: dict):
    try:
        SHARED_INVITE_DIR.mkdir(parents=True, exist_ok=True)
        SHARED_INVITE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError as e:
        logger.warning('共享邀请文件写入失败: %s', e)


class InviteHistoryItem(BaseModel):
    cooperation_type: CooperationType
    time: DateTime


class InviteInfo(BaseModel):
    # 被邀请人员昵称
    name: str = Field(default="", description='name_help')
    default_invite_type: CooperationSelectMaskDescription = Field(default=CooperationSelectMaskDescription.JadeAndFood,
                                                                  description='default_invite_type_help')

    # 协作任务类型   上次邀请时间
    invite_history_1: DateTime = Field(default=DateTime.fromisoformat("2023-01-01 00:00:00"),
                                       description='invite_history_1_help')
    invite_history_2: DateTime = Field(default=DateTime.fromisoformat("2023-01-01 00:00:00"),
                                       description='invite_history_2_help')
    invite_history_4: DateTime = Field(default=DateTime.fromisoformat("2023-01-01 00:00:00"),
                                       description='invite_history_4_help')
    invite_history_8: DateTime = Field(default=DateTime.fromisoformat("2023-01-01 00:00:00"),
                                       description='invite_history_8_help')
    # [AI-2026-11-19] 现世勾协单独计时：大号可以同时挂现世勾协和普通勾协，两者互不占额度。
    # 界面上不显示（dynamic_hide），只在配置文件里保存。
    invite_history_jade_realworld: DateTime = Field(default=DateTime.fromisoformat("2023-01-01 00:00:00"),
                                                    description='invite_history_jade_realworld_help')

    hide_fields = dynamic_hide('invite_history_jade_realworld')

    @staticmethod
    def _history_field(ctype: CooperationType, realworld: bool = False) -> str:
        """现世勾协用独立字段，其余类型沿用 invite_history_<类型值>。"""
        if ctype == CooperationType.Jade and realworld:
            return 'invite_history_jade_realworld'
        return "invite_history_" + str(ctype)

    def need_invite(self, ctype: CooperationType, realworld: bool = False):
        if not ctype & CooperationSelectMask[self.default_invite_type.value]:
            return False
        last_time = self.__getattribute__(self._history_field(ctype, realworld))

        now = datetime.now()
        if now - last_time > timedelta(hours=13):
            return True
        if (last_time.hour >= 18 or last_time.hour < 5) and (18 > now.hour >= 5):
            return True
        if (5 <= last_time.hour < 18) and now.hour >= 18:
            return True
        return False

    def update_invite_history(self, ctype: CooperationType, name=None, realworld: bool = False):
        if name != self.name:
            return
        self.__setattr__(self._history_field(ctype, realworld), datetime.now())

    def is_valid(self):
        return self.name != "" and self.name is not None


class JadeAccountInfo(AccountInfo):
    """FindJade 的小号配置：在通用账号信息上增加只读的「邀请状态」。

    [AI-2026-11-15] 状态按小号记录（哪个号刷出了协作、邀请成不成功），
    便于人工排查/修正；type='status' 让 OASX 走只读文本分支。
    """
    invite_status: str = Field(default="", description='invite_status_help',
                               json_schema_extra={'type': 'status'})


class FindJadeConfig(ConfigBase, extra='allow'):
    # 被邀请人数
    invite_info_count: int = Field(default=1, ge=1, description='invite_info_count_help')
    # 小号数
    sup_account_count: int = Field(default=1, ge=1, description='sup_account_count_help')
    # [AI-2026-11-15] 邀请成功后是否继续切小号。放在本组内而非 FindJade 顶层：
    # module/config/config_model.py 的 extract_groups 只支持顶层是模型或列表，标量会抛 KeyError。
    continue_after_invited: bool = Field(default=True, description='continue_after_invited_help')
    # [AI-2026-12-01] 与其他实例（oas1/oas2/oas3）共用「大号本时间段是否已邀」的状态。
    # 勾选才读写共享文件；不勾选完全走本机时间判断，行为与原来一致。
    share_invite: bool = Field(default=False, description='share_invite_help')


class FindJade(ConfigBase):
    # [AI-2026-12-01] 当前实例名（oas1/oas2/oas3），写共享占位时用。PrivateAttr 不参与序列化。
    _config_name: str = PrivateAttr(default='oas')
    # [AI-2026-12-01] 最近一次 get_invite_name 被共享挡下的原因，供上层写进 invite_status
    _last_skip_reason: str = PrivateAttr(default='')

    scheduler: Scheduler = Field(default_factory=Scheduler)
    find_jade_config: FindJadeConfig = Field(default_factory=FindJadeConfig)
    # [AI-2026-11-15] 执行完任务切回账号：角色名留空则不切回（沿用现有行为）。
    # 必须是顶层模型（$ref），配置页才会渲染成独立卡片。
    return_account: AccountInfo = Field(default_factory=AccountInfo, description='return_account_help')
    # 邀请人员信息
    invite_info_list: list[InviteInfo] = None
    # 小号信息
    sup_account_list: list[JadeAccountInfo] = None

    def _shared_enabled(self) -> bool:
        # [AI-2026-12-01] 共享文件按类型存状态，只支持单个被邀请大号；多号时退回本机判断，
        # 否则第一个大号占位后，第二个大号在同一时间段内永远轮不到。
        if not self.find_jade_config.share_invite:
            return False
        return len(self.invite_info_list or []) <= 1

    def _shared_claim(self, info: InviteInfo, ctype: CooperationType, realworld: bool = False):
        """[AI-2026-12-01] 共享模式下判断本轮要不要邀。

        返回 (shared, allow, reason)：
        - shared=False：本机不参与共享（大号名没填），调用方退回本机时间判断
        - allow=True：抢到占位，可以去邀请；False 时 reason 说明被谁挡下
        """
        if not ''.join((info.name or '').split()):
            return False, False, '大号名为空'
        field = InviteInfo._history_field(ctype, realworld)
        try:
            with FileLock(str(SHARED_INVITE_LOCK), timeout=2):
                data = _read_shared()
                now = datetime.now()
                # [AI-2026-12-01] 占位按字段分开：普通勾协与现世勾协是两个不同的悬赏，
                # 大号可以同时接，一类在邀不该把另一类挡住。旧格式（'by' 在顶层）直接丢弃。
                reserves = data.get('reserve') or {}
                if 'by' in reserves:
                    reserves = {}
                reserve = reserves.get(field) or {}
                until = _parse_dt(reserve.get('until'))
                if until and until > now:
                    return True, False, f"{reserve.get('by')} 正在邀请"
                last = _parse_dt(data.get(field))
                # [AI-2026-12-01] 首次勾选共享时文件为空：用本机同字段的记录补位，
                # 否则刚勾上就会在本时间段重复邀一次。只在共享字段缺失时生效。
                if last is None:
                    local = getattr(info, field, None)
                    if isinstance(local, datetime) and invite_slot_key(local) == invite_slot_key(now):
                        data[field] = local.isoformat()
                        _write_shared(data)
                        return True, False, '本时间段已邀过'
                if last and invite_slot_key(last) == invite_slot_key(now):
                    return True, False, '本时间段已邀过'
                reserves[field] = {
                    'by': self._config_name,
                    'until': (now + timedelta(seconds=SHARED_RESERVE_TTL)).isoformat(),
                }
                data['reserve'] = reserves
                _write_shared(data)
                return True, True, ''
        except Timeout:
            return True, False, '共享文件被占用'

    def _shared_commit(self, ctype: CooperationType, realworld: bool = False):
        """[AI-2026-12-01] 邀请成功：写入本时间段的时刻，并清掉自己占的位。"""
        if not self._shared_enabled():
            return
        field = InviteInfo._history_field(ctype, realworld)
        try:
            with FileLock(str(SHARED_INVITE_LOCK), timeout=2):
                data = _read_shared()
                data[field] = datetime.now().isoformat()
                # [AI-2026-12-01] 只清自己这一类的占位，别把另一类的占位一起清掉
                reserves = data.get('reserve') or {}
                if 'by' in reserves:
                    reserves = {}
                if (reserves.get(field) or {}).get('by') == self._config_name:
                    reserves.pop(field, None)
                if reserves:
                    data['reserve'] = reserves
                else:
                    data.pop('reserve', None)
                _write_shared(data)
                # [AI-2026-12-02][DEBUG] 记录落定，供跑完核对共享文件是否按预期写入
                logger.warning('[shared] %s commit %s', self._config_name, field)
        except Timeout:
            logger.warning('共享邀请文件被占用，邀请时间未能写入')

    def _shared_release(self, ctype: CooperationType, realworld: bool = False):
        """[AI-2026-12-01] 邀请失败：只清自己占的位，时间不动，让其他实例下一轮能接上。"""
        if not self._shared_enabled():
            return
        field = InviteInfo._history_field(ctype, realworld)
        try:
            with FileLock(str(SHARED_INVITE_LOCK), timeout=2):
                data = _read_shared()
                reserves = data.get('reserve') or {}
                if 'by' in reserves:
                    reserves = {}
                if (reserves.get(field) or {}).get('by') == self._config_name:
                    reserves.pop(field, None)
                    if reserves:
                        data['reserve'] = reserves
                    else:
                        data.pop('reserve', None)
                    _write_shared(data)
        except Timeout:
            pass

    def release_shared(self, ctype: CooperationType, name: str, realworld: bool = False):
        """供 WantedQuests 的失败回调调用。"""
        for info in self.invite_info_list:
            if info.name != name:
                continue
            self._shared_release(ctype, realworld)
            break

    def get_invite_name(self, ctype: CooperationType, realworld: bool = False):
        # [AI-2026-12-01] 共享跳过的原因要带到邀请状态里，不能只返回空串让上层猜
        self._last_skip_reason = ''
        for info in self.invite_info_list:
            # 类型不在这个大号的勾选范围内
            if not ctype & CooperationSelectMask[info.default_invite_type.value]:
                continue
            # [AI-2026-12-01] 勾了共享就先走共享判定；共享模式不再看本机时间，以共享文件为准
            if self._shared_enabled():
                shared, allow, reason = self._shared_claim(info, ctype, realworld)
                if shared:
                    if allow:
                        # [AI-2026-12-02][DEBUG] 记录抢到占位的实例与类型，供跑完核对谁在邀请
                        logger.warning('[shared] %s claim ok: type=%s realworld=%s', self._config_name, ctype, realworld)
                        return info.name
                    logger.info('共享跳过 %s: %s', ctype, reason)
                    self._last_skip_reason = reason
                    continue
            if info.need_invite(ctype, realworld):
                return info.name
        return ""

    def update_invite_history(self, ctype: CooperationType, name: str, realworld: bool = False):
        # 更新邀请信息
        for info in self.invite_info_list:
            if info.name != name:
                continue
            info.update_invite_history(ctype, name, realworld)
            # [AI-2026-12-01] 本机时间与共享文件一起落定
            self._shared_commit(ctype, realworld)

    def update_account_login_history(self, account: AccountInfo):
        accountInfoList = self.sup_account_list
        for info in accountInfoList:
            if info.character != account.character or info.svr != account.svr:
                continue
            info.last_complete_time = datetime.now()
            break

    def get_cooperation_type_mask(self) -> CooperationSelectMaskDescription:
        """
            根据配置中各个邀请人 的邀请类型
            综合得出该值
        """
        result = CooperationSelectMask.NoInvite
        for info in self.invite_info_list:
            result |= CooperationSelectMask[info.default_invite_type]
        name = CooperationSelectMask(result).name
        return CooperationSelectMaskDescription(name)

    @model_validator(mode='before')
    @classmethod
    def validator_all(cls, v: dict) -> Any:
        invite_info_count = v.get('find_jade_config', {}).get('invite_info_count', 1)
        sup_account_count = v.get('find_jade_config', {}).get('sup_account_count', 1)

        def validator_list(list_name, data, item_type=None, list_size=1):
            if list_name not in data:
                data[list_name] = []

            remove_keys = []
            for key, value in data.items():
                if list_name == key or list_name not in key:
                    continue
                try:
                    item = item_type(**value)
                    if item.is_valid():
                        data[list_name].append(item)
                    remove_keys.append(key)
                except ValidationError as e:
                    pass
                except TypeError as e:
                    pass

            for key in remove_keys:
                del data[key]

            if item_type is not None:
                if len(data[list_name]) < list_size:
                    for i in range(list_size - len(data[list_name])):
                        data[list_name].append(item_type())

        validator_list('invite_info_list', v, InviteInfo, invite_info_count)
        validator_list('sup_account_list', v, JadeAccountInfo, sup_account_count)

        return v

    @model_serializer()
    def serializer_model(self, value: Any) -> Dict[str, Any]:
        properties = self.__dict__
        data = {}
        # [AI-2026-11-19] 把序列化上下文透传给子模型，否则 dynamic_hide 在自定义序列化里会失效
        # （配置页拿 schema 时传的是 {'hide': True}，用来隐藏 invite_history_jade_realworld）。
        context = getattr(value, 'context', None)

        def v_dump(v):
            try:
                return v.model_dump(context=context) if context else v.model_dump()
            except AttributeError as e:
                logger.error(e)
                return v

        for key, value in properties.items():
            if isinstance(value, list):
                for index, v in enumerate(value):
                    data[f'{key}_{index + 1}'] = v_dump(v)
            else:
                data[key] = v_dump(value)
        return data
