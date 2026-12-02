# This Python file uses the following encoding: utf-8
from datetime import datetime, timedelta

from module.exception import RequestHumanTakeover, TaskEnd
from module.logger import logger
from module.atom.ocr import RuleOcr
from tasks.Component.Buy.buy import Buy
from tasks.Component.SwitchAccount.switch_account import SwitchAccount
from tasks.GameUi.page import page_mall, page_mall_recommend
from tasks.TicketShop.config import TicketAccountInfo
from tasks.WeeklyPurchase.mall.navbar import MallNavbar

# [AI-2026-11-24] 勾玉位单独用 Digit 模式。
# 共用的 O_MALL_RESOURCE_3 是 Quantity 模式，内部先做文本检测再取框，
# 检测不出来就直接返回 0（御坂0003 连续 5 帧全 0，而同帧同 ROI 用 Digit
# 能稳定读出 1869）。Digit 先走整行识别，容错更高。
# 不动共用素材，WeeklyPurchase 等其他任务不受影响。
# [AI-2026-12-02] ROI 由 (578,11,87,38) 改为 (538,11,110,38)，原左右两侧都切到数字：
# - 左 578 太靠右。顶栏数字是右对齐的，右端固定在 x≈630，位数越多越往左伸：
#   4 位从 582 起、5 位从 566 起（实测 30190 起于 566、23838 起于 567），
#   578 只够 4 位，5 位会切掉前 1~2 位，实机出现 30190→190、23838→3838。
#   新左边界 538 = 勾玉图标右缘（红色像素最右 533）+ 5px，不碰图标。
# - 右 665 把「+」图标（652~667）整个框了进来，模型偶发退化成只输出末位
#   （oas3 的 1889 读成 9）或整个读不出（同一图读成 0）。
#   新右边界 648 落在数字（≤630）与「+」（652）之间的 22px 空隙里。
# 实机三台（寄售屋界面）回归：30190 / 23838 / 1889 全部正确。
O_TICKET_JADE = RuleOcr(roi=(538, 11, 110, 38), area=(538, 11, 110, 38),
                        mode="Digit", method="Default", keyword="", name="ticket_jade")


class ScriptTask(Buy, MallNavbar):
    """寄售券购买：逐个切小号，在寄售屋把本周剩余的兑换次数买满。

    判定全部依赖界面读数（AI-2026-11-20 实机确认）：
    - 「本周剩余数量」=0 → 已兑换；买 1~9 次商品仍在原位、数字递减，售罄才移到最后
    - 勾玉是顶栏第 3 个资源位
    """

    def run(self):
        conf = self.config.ticket_shop
        if not conf.sup_account_list:
            self._seed_from_find_jade(conf)

        all_success = True
        switched = False

        for info in conf.sup_account_list:
            if not info.is_valid():
                continue
            # [AI-2026-11-20] 本周已买满的号直接跳过，不切号：切号一次约 40~60 秒，
            # 15 个号空跑一轮要十分钟。状态不再在轮次开始时清空，否则无法判断。
            if self._is_done_this_week(info):
                logger.info("寄售券：%s-%s 本周已兑换，跳过登录", info.character, info.svr)
                continue

            if not SwitchAccount(self.config, self.device, info).switchAccount():
                logger.warning("寄售券：切换 %s-%s 失败，跳过该号", info.character, info.svr)
                info.ticket_status = '切换失败'
                self.config.save()
                all_success = False
                continue
            switched = True

            amount = None
            try:
                status, ok, amount = self._exchange_ticket()
            except RequestHumanTakeover:
                raise
            except Exception as e:
                logger.error("寄售券：%s-%s 执行异常 %s", info.character, info.svr, e)
                status, ok = f'执行异常({type(e).__name__})', False

            info.ticket_status = status
            if amount:
                # [AI-2026-11-20] 记录当前的寄售券持有数，方便在配置页直接看
                # [AI-2026-11-23] 读不到时 amount 是空串，保留上一次的值，别清空
                info.ticket_amount = str(amount)
            if ok:
                # 成功买满才记时间，供下周判断；勾玉不足/失败不记，下轮继续重试
                info.last_complete_time = datetime.now()
            self.config.save()
            all_success = all_success and ok
            logger.info("寄售券：%s-%s -> %s", info.character, info.svr, status)

        if switched:
            self._switch_back()

        # 整轮全部「已兑换」才算成功（用户确认）
        self.next_run('TicketShop', success=all_success)
        raise TaskEnd('TicketShop')

    @staticmethod
    def _week_start(now: datetime) -> datetime:
        """本周起点：周一 09:00（游戏周常刷新时间，用户确认）。

        周一 09:00 之前仍算上一周，所以往前推 7 天。
        """
        monday = now - timedelta(days=now.weekday())
        start = monday.replace(hour=9, minute=0, second=0, microsecond=0)
        if now < start:
            start -= timedelta(days=7)
        return start

    def _is_done_this_week(self, info) -> bool:
        return (info.ticket_status == '已兑换'
                and info.last_complete_time >= self._week_start(datetime.now()))

    def _read_stable(self, rule, tries=5, interval=0.6, allow_zero=False, need=2):
        """连续读到一致的值才采信，绕开入场动画和单帧抖动。

        [AI-2026-11-23] 御坂0003 实有 1849 勾玉，切号后第一帧读到 0，
        被当成真实值判成「勾玉不足」。单帧读取不可信，改为多帧一致才返回。
        读不稳时返回 None，由调用方报「界面异常」，不再猜测。
        """
        last = None
        hits = 0
        for _ in range(tries):
            self.screenshot()
            value = rule.ocr(self.device.image)
            ok = isinstance(value, int) and (allow_zero or value > 0)
            if not ok:
                last, hits = None, 0
            elif value == last:
                hits += 1
                if hits >= need:
                    return value
            else:
                last, hits = value, 1
            self.device.sleep(interval)
        return None

    def _exchange_ticket(self):
        """在当前小号上交兑换，返回 (状态文案, 是否成功, 持有数量)。"""
        threshold = self.config.ticket_shop.ticket_shop_config.jade_threshold

        self.goto_page(page_mall_recommend, confirm_wait=2.5, accepted_pages=(page_mall,))
        self._enter_consignment()
        self.ui_click(self.I_CON_ENTER, self.I_CON_ENTER_CHECK)

        # [AI-2026-11-20] 先读数字再找商品：售罄后商品会挪到最后一格，
        # 用固定槽位等它会超时，但「本周剩余数量」标签的位置不变。
        # [AI-2026-11-23] 进入寄售屋后先给数字一点渲染时间，再按多帧一致读数
        self.device.sleep(1.0)
        # 顶栏第 5 个资源位就是寄售券持有数量（实机核对：23176/0/6000 中取 6000）
        amount = self._read_stable(self.O_MALL_RESOURCE_5)
        amount_text = '' if amount is None else str(amount)

        # 剩余次数允许为 0（本周已兑换），所以放宽 allow_zero 并要求连读 3 帧稳定
        remain = self._read_stable(self.O_CON_NUMBER, allow_zero=True, need=3)
        if remain is None:
            return '界面异常(读不到剩余数量)', False, amount_text
        if remain == 0:
            logger.info("寄售券：本周剩余 0 次，已兑换（持有 %s）", amount_text)
            return '已兑换', True, amount_text

        jade = self._read_stable(O_TICKET_JADE)
        if jade is None:
            return '界面异常(读不到勾玉)', False, amount_text
        if jade < threshold:
            logger.warning("寄售券：勾玉 %s 低于门槛 %s，跳过（持有 %s）", jade, threshold, amount_text)
            return f'勾玉不足({jade})', False, amount_text

        logger.info("寄售券：剩余 %s 次，勾玉 %s，开始兑换", remain, jade)
        result = self.buy_more(self.I_CON_TICKET)
        if result is False:
            # 弹窗里提示已达上限/勾玉不足都会走到这里，复核一次再定性
            after = self._read_stable(self.O_CON_NUMBER, allow_zero=True, need=3)
            held = self._read_stable(self.O_MALL_RESOURCE_5)
            held_text = '' if held is None else str(held)
            if after == 0:
                return '已兑换', True, held_text
            return f'购买失败(剩余 {after})', False, held_text

        after = self._read_stable(self.O_CON_NUMBER, allow_zero=True, need=3)
        held = self._read_stable(self.O_MALL_RESOURCE_5)
        held_text = '' if held is None else str(held)
        if after == 0:
            logger.info("寄售券：兑换完成，剩余 0 次（持有 %s）", held_text)
            return '已兑换', True, held_text
        return f'购买失败(剩余 {after})', False, held_text

    def _seed_from_find_jade(self, conf):
        """首次运行：把小号列表从「寻找协作」复制一份，省得重填。"""
        source = self.config.find_jade.sup_account_list or []
        if not source:
            logger.warning("寄售券：寻找协作里没有小号，无法自动导入")
            return
        conf.sup_account_list = [TicketAccountInfo(**item.model_dump()) for item in source]
        conf.ticket_shop_config.sup_account_count = len(conf.sup_account_list)
        self.config.save()
        logger.info("寄售券：已从寻找协作导入 %s 个小号", len(conf.sup_account_list))

    def _switch_back(self):
        """按 return_account 切回；失败重试 2 次仍不成功则交人工。"""
        account = self.config.ticket_shop.return_account
        if account is None or not account.is_valid():
            return
        if not account.account:
            logger.warning('寄售券：return_account 已填角色名但没填账号，无法切回')
            return
        for attempt in range(1, 4):
            logger.info('寄售券：切回 %s-%s（第 %d 次）', account.character, account.svr, attempt)
            if SwitchAccount(self.config, self.device, account).switchAccount():
                logger.info('寄售券：切回成功 %s-%s', account.character, account.svr)
                return
            logger.warning('寄售券：切回失败（第 %d 次）%s-%s', attempt, account.character, account.svr)
        raise RequestHumanTakeover

    def next_run(self, task: str, success: bool = True):
        """按「成功/失败间隔」推算下一次：finish=True 表示以完成时间为基准。"""
        self.set_next_run(task, finish=True, success=success)
