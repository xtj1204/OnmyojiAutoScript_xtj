import math
import time

from module.atom.click import RuleClick
from module.atom.gif import RuleGif
from module.atom.image import RuleImage
from module.atom.ocr import RuleOcr
from module.image.operators import threshold_bgr_to_inverted_rgb
from module.logger import logger
from tasks.Component.SwitchAccount.assets import SwitchAccountAssets
from tasks.Component.SwitchAccount.switch_account_config import AccountInfo
from tasks.base_task import BaseTask


class LoginAccount(BaseTask, SwitchAccountAssets):

    def get_svr_name(self):
        self.screenshot()
        ocrRes = self.O_SA_LOGIN_FORM_SVR_NAME.ocr(self.device.image)
        return ocrRes

    def switch_svr(self, svrName: str):
        """
            需保证账号已登录 且处于登录界面
        @param svrName:
        @type svrName:
        """
        self.O_SA_LOGIN_FORM_SVR_NAME.keyword = svrName
        if self.ocr_appear(self.O_SA_LOGIN_FORM_SVR_NAME):
            return True
        self.ui_click(self.C_SA_LOGIN_FORM_SWITCH_SVR_BTN, self.I_SA_CHECK_SELECT_SVR_1, 1.5)
        # 展开底部角色列表,显示角色所属服务器
        self.screenshot()
        if self.appear(self.I_SA_CHECK_SELECT_SVR_1) and (not self.appear(self.I_SA_CHECK_SELECT_SVR_2)):
            self.click(self.O_SA_SELECT_SVR_CHARACTER_LIST)

        self.O_SA_SELECT_SVR_SVR_LIST.keyword = svrName
        found = False
        lastSvrList: tuple = ()
        while 1:
            self.screenshot()
            self.device.image = threshold_bgr_to_inverted_rgb(self.device.image, threshold=100)

            ocrRes = self.O_SA_SELECT_SVR_SVR_LIST.detect_and_ocr(self.device.image)
            # 受限于图像识别文字准确率,此处对识别结果与实际服务器名字 进行检查 字重合度大于阈值 就认为查找成功
            thresh = 0.5
            ocrSvrList = [res.ocr_text for res in ocrRes]
            for index, ocrSvrName in enumerate(ocrSvrList):
                if len(ocrSvrName) < 3:
                    break
                tmp = set(svrName).intersection(set(ocrSvrName))
                if len(tmp) > max(len(svrName), len(ocrSvrName)) * thresh:
                    logger.info("found svr %s which is similar with %s", ocrSvrName, svrName)
                    found = True
                    # 确定点击位置
                    box = ocrRes[index].box
                    self.O_SA_SELECT_SVR_SVR_LIST.area = [self.O_SA_SELECT_SVR_SVR_LIST.roi[0] + box[0][0],
                                                          self.O_SA_SELECT_SVR_SVR_LIST.roi[1] + box[0][1],
                                                          box[1][0] - box[0][0],
                                                          box[2][1] - box[1][1]]
                    # 跳出此层for循环
                    break
            # 两次OCR结果相等表示滑动到最右侧
            if found or lastSvrList == ocrSvrList:
                break
            lastSvrList = ocrSvrList
            self.swipe(self.S_SA_SVR_SWIPE_LEFT)
            time.sleep(3.5)
        if found:
            self.click(self.O_SA_SELECT_SVR_SVR_LIST, interval=1.5)
            return True
        # 没找到 点击空白区域关闭选择服务器界面
        self.click(self.C_SA_LOGIN_FORM_CANCEL_SVR_SELECT)
        return False

    @staticmethod
    def _name_matches(item: str, target: str) -> bool:
        """[AI-2026-11-10] OCR 常把角色名/服务器名与相邻文字粘连（实测"如旧"读成"如旧日"），
        故允许 2 字以内的多余字符，避免严格相等漏判。"""
        if not target:
            return False
        if item == target:
            return True
        return target in item and len(item) - len(target) <= 2

    @staticmethod
    def _list_overlap(prev, cur) -> bool:
        """[AI-2026-12-08] 翻页体检：新屏里至少要有一条文字能在上一屏里找到，才算「接上了」。
        时间文字（分钟前/小时前）每屏都有，必须排除，否则会永远判成有重叠、体检失效。
        只认 3 个字以上的文本（服务器名、御坂00xx 这类），2 字角色名漏掉不影响判定。
        返回 False 表示这一滑跨过了整屏（跳行）或页面被重排，调用方应停止扫描。
        """
        skip = ('分钟前', '小时前', '秒前', '天前', '刚刚')
        prev = [x for x in prev if len(x) >= 3 and x not in skip]
        for item in cur:
            if len(item) < 3 or item in skip:
                continue
            for old in prev:
                if item == old or item in old or old in item:
                    return True
        return False

    @classmethod
    def _locate_by_svr(cls, names, boxes, character_name: str, svr_name: str):
        """[AI-2026-11-10] 同名角色跨服时只按名字会点到第一个（实测两个号都叫 Yuu），
        改为先定位服务器名，再取它下方同列的、名字匹配的那个角色。
        找不到返回 None，由调用方回退到原来的按名字匹配。"""
        for svr_index, text in enumerate(names):
            if not cls._name_matches(text, svr_name):
                continue
            svr_x, svr_y = boxes[svr_index][0][0], boxes[svr_index][0][1]
            for char_index, item in enumerate(names):
                if not cls._name_matches(item, character_name):
                    continue
                char_x, char_y = boxes[char_index][0][0], boxes[char_index][0][1]
                if abs(char_x - svr_x) < 150 and 0 < (char_y - svr_y) < 110:
                    return char_index
        return None

    def switch_character(self, characterName: str, svrName: str = None):
        """
              需保证账号已登录 且处于登录界面
        @param characterName:
        @param svrName: 服务器名，用于同名角色消歧；为空时退回只按角色名匹配
        @return:
        @rtype:
        """
        logger.info("start switch_character")
        # [AI-2026-12-12] 点「切换服务器」进选择区域页。原 ui_click 仅以 OCR「已有角色」全等作 stop，
        # OCR 漏字/按钮未渲染/点击未生效时会无限连点直至触发 GameTooManyClickError（12-11 09:56 事故点）。
        # 改为三保险：OCR「已有角色」 或 模板标志1(未选中态) 或 标志2(选中态) 任一命中即停。
        # 此步只判「是否进入选择区域页」，无需区分按钮选中/未选中，标志1/2 任一命中均代表已进入。
        while 1:
            self.screenshot()
            if (self.appear(self.O_SA_CHECK_SELECT_SVR)
                    or self.appear(self.I_SA_CHECK_SELECT_SVR_1)
                    or self.appear(self.I_SA_CHECK_SELECT_SVR_2)):
                break
            self.click(self.C_SA_LOGIN_FORM_SWITCH_SVR_BTN, interval=1)
        # 展开底部角色列表,显示角色所属服务器
        self.screenshot()
        while (not self.appear(self.I_SA_CHECK_SELECT_SVR_2)) and self.appear(self.I_SA_CHECK_SELECT_SVR_1):
            logger.info("open svr icon")
            self.click(self.C_SA_SELECT_SVR_CHARACTER_LIST, interval=1.5)
            self.wait_until_appear(self.I_SA_CHECK_SELECT_SVR_2, False, 1)
            # self.ui_click(self.C_SA_SELECT_SVR_CHARACTER_LIST, self.I_SA_CHECK_SELECT_SVR_2, 1.5)
            self.screenshot()

        self.O_SA_SELECT_SVR_CHARACTER_LIST.keyword = characterName
        lastCharacterNameList = []
        same_count = 0
        swipe_count = 0
        while 1:
            self.screenshot()
            ocrRes = self.O_SA_SELECT_SVR_CHARACTER_LIST.detect_and_ocr(self.device.image)
            # 去除角色等级数字
            characterNameList = [ocrResItem.ocr_text.lstrip('1234567890 ([<>])【】（）《》') for ocrResItem in ocrRes]
            logger.info(characterNameList)
            ocrResBoxList = [ocrResItem.box for ocrResItem in ocrRes]
            # [AI-2026-11-10] 先按「服务器名 + 角色名」定位，避免同名角色点到别的服；
            # 定位不到（服务器名 OCR 失败等）再退回原来的按名字匹配，保证不比改动前更差。
            target_index = None
            if svrName:
                target_index = self._locate_by_svr(characterNameList, ocrResBoxList, characterName, svrName)
            if target_index is None:
                candidates = [i for i, text in enumerate(characterNameList)
                              if self._name_matches(text, characterName)]
                # [AI-2026-11-10] 只传名字（老调用方式）或名字唯一时才猜；同名多个又没定位到
                # 对应服务器时宁可不点，交给上层 switch_svr 兜底，避免又切到别的号。
                if len(candidates) == 1 or not svrName:
                    target_index = candidates[0] if candidates else None
                elif candidates:
                    logger.warning(
                        "同名角色 %s 有 %d 个，未能按服务器 %s 定位，跳过以免切错号",
                        characterName, len(candidates), svrName,
                    )
            if target_index is not None:
                index = target_index
                tmp = self.O_SA_SELECT_SVR_CHARACTER_LIST
                from copy import deepcopy
                tmpClick = RuleClick(
                    roi_back=deepcopy(tmp.roi),
                    roi_front=[
                        tmp.roi[0] + ocrResBoxList[index][0][0],
                        tmp.roi[1] + ocrResBoxList[index][0][1],
                        ocrResBoxList[index][1][0] - ocrResBoxList[index][0][0],
                        ocrResBoxList[index][2][1] - ocrResBoxList[index][1][1]],
                    name="tmpClick"
                )

                # 此时 tmp 内存储的时角色名位置,而点击角色名没有反应
                # 所以需要获取到对应的服务器图标位置
                tmpClick.roi_front[1] -= 30
                # [AI-2026-11-10] I_SA_CHECK_SELECT_SVR_2 表示"角色列表已展开"，点角色时它必然在，
                # 拿它当 stop 会让 ui_click_until_disappear 第一轮就 break、零次点击，
                # 但下面照样 return True，导致"login Success 了却还是上一个角色"。改为直接点击卡片。
                self.click(tmpClick, interval=3)
                self.device.sleep(1.5)
                logger.info("character %s found,and clicked svr icon", characterName)
                return True
            # [AI-2026-12-08] 到底判定：要连续两屏完全相同才算到底。单次手势没被识别时
            # 画面也不会变，原来判一次就 break，会把后面的角色当成"不存在"漏掉。
            if lastCharacterNameList == characterNameList:
                same_count += 1
                if same_count >= 2:
                    break
            else:
                same_count = 0
            # [AI-2026-12-08] 翻页体检：新屏和上一屏对不上，说明这一滑跨过了整屏（跳行）
            # 或页面被重排，再往下扫只会带着缺口自欺欺人，直接停下交给"没找到"处理。
            if lastCharacterNameList and not self._list_overlap(lastCharacterNameList, characterNameList):
                logger.warning('角色列表翻页无重叠,判定滑过头,停止扫描')
                break
            if swipe_count >= 12:
                logger.warning('角色列表已滑 %d 次仍未找到 %s,停止扫描', swipe_count, characterName)
                break
            logger.info(f'{characterName} not found,start swipe')
            lastCharacterNameList = characterNameList
            # [AI-2026-12-08] 小步长滑动（约 1 行）：原 S_SA_ACCOUNT_LIST_UP 一次滚 5 行会整行跳过目标
            self.swipe(self.S_SA_CHARACTER_LIST_UP)
            swipe_count += 1
            # 等待滑动动画完成
            time.sleep(1.2)

        # [AI-2026-12-08] 找不到就点右上角 X 关掉「选择区域」页再返回 False：
        # 老坐标 (50,70,60,360) 在新版全屏页上是背景、点了没反应，页面留在那儿会让后续切号
        # 被判成 Unknown Page。关页后由调用方跳过这个号（FindJade/TicketShop/FriendBattle 都是 continue）。
        # 用 OCR「已有角色」判断页面是否还在——I_SA_CHECK_SELECT_SVR_2 那张图在新版页面上位置偏了 17px，
        # 限定 ROI 内只有 0.36，判不出来。先点一次再校验，OCR 失灵时最多少点，不会误判成已关。
        self.click(self.C_SA_CLOSE_SELECT_SVR_PAGE, 1.5)
        for _ in range(2):
            self.screenshot()
            if not self.ocr_appear(self.O_SA_CHECK_SELECT_SVR):
                break
            self.click(self.C_SA_CLOSE_SELECT_SVR_PAGE, 1.5)
        return False

    def jump2SelectAccount(self):
        """
            跳转到切换账号页面 该页面有红色登录按钮
        @return:
        @rtype:
        """
        while 1:
            if self.appear(self.I_SA_NETEASE_GAME_LOGO) and self.appear(self.I_SA_ACCOUNT_LOGIN_BTN):
                return
            if self.appear_then_click(self.I_SA_SWITCH_ACCOUNT_BTN, interval=1.5):
                continue
            if self.appear(self.I_CHECK_LOGIN_FORM):
                self.click(self.C_SA_LOGIN_FORM_USER_CENTER, 1.5)
                continue
        return

    def selectAccount(self, accountInfo: AccountInfo):
        logger.info("start selectAccount")
        self.O_SA_ACCOUNT_ACCOUNT_LIST.keyword = accountInfo.account
        self.O_SA_ACCOUNT_ACCOUNT_SELECTED.keyword = accountInfo.account
        # 正常情况一次就行,但防不住OCR搞幺蛾子 保险起见 多来几次吧 反正挂机不差这点
        for i in range(3):
            while 1:
                self.screenshot()
                if self.appear(self.I_SA_ACCOUNT_DROP_DOWN_CLOSED):
                    if self.ocr_appear(self.O_SA_ACCOUNT_ACCOUNT_SELECTED):
                        return True
                    self.ui_click_until_disappear(self.I_SA_ACCOUNT_DROP_DOWN_CLOSED,
                                                  interval=1.5)
                    continue

                # 账号列表已打开状态
                ocrRes = self.O_SA_ACCOUNT_ACCOUNT_LIST.detect_and_ocr(self.device.image)

                # 找到该账号
                for index, ocr_account in enumerate([ocrResItem.ocr_text for ocrResItem in ocrRes]):
                    if not accountInfo.is_account_alias(ocr_account):
                        continue
                    # if accountInfo.account in [ocrResItem.ocr_text for ocrResItem in ocrRes]:
                    #     index = [ocrResItem.ocr_text for ocrResItem in ocrRes].index(accountInfo.account)
                    ocrResBoxList = [ocrResItem.box for ocrResItem in ocrRes]
                    self.O_SA_ACCOUNT_ACCOUNT_LIST.area = [
                        self.O_SA_ACCOUNT_ACCOUNT_LIST.roi[0] + ocrResBoxList[index][0][
                            0],
                        self.O_SA_ACCOUNT_ACCOUNT_LIST.roi[1] + ocrResBoxList[index][0][
                            1],
                        ocrResBoxList[index][1][0] - ocrResBoxList[index][0][0],
                        ocrResBoxList[index][2][1] - ocrResBoxList[index][1][1]]
                    time.sleep(1)
                    self.click(self.O_SA_ACCOUNT_ACCOUNT_LIST)
                    logger.info("account [ %s ] found", accountInfo.account)
                    return True

                # 未找到该账号
                if self.appear(self.I_SA_ACCOUNT_DROP_DOWN_ADD_ACCOUNT):
                    break
                self.swipe(self.S_SA_ACCOUNT_LIST_UP, 1.5)
                time.sleep(0.5)
        logger.info("account [ %s ] not found ", accountInfo.account)
        return False

    # def loginSubmit(self, appleOrAndroid: bool):
    #     """
    #
    #     @param appleOrAndroid: 安卓平台还是苹果平台
    #     @type appleOrAndroid:   False           Apple
    #                             True            Android
    #     @return:
    #     @rtype:
    #     """
    #     self.screenshot()
    #     if not (self.appear(self.I_SA_ACCOUNT_LOGIN_BTN) and self.appear(self.I_SA_NETEASE_GAME_LOGO)):
    #         # 不在登录界面,返回失败
    #         return False
    #     self.ui_click(self.C_SA_LOGIN_FORM_LOGIN_BTN, self.I_SA_LOGIN_FORM_APPLE, 1)
    #     if appleOrAndroid:
    #         logger.info("APPLE selected")
    #         self.ui_click_until_disappear(self.I_SA_LOGIN_FORM_APPLE, 1)
    #     else:
    #         logger.info("ANDROID selected")
    #         self.ui_click_until_disappear(self.I_SA_LOGIN_FORM_ANDROID, 1)
    #     return True

    def login(self, accountInfo: AccountInfo) -> bool:
        """

        @param accountInfo:
        @type accountInfo:
        @return:    True    点击了"进入游戏"按钮
                    False   未找到相应角色
        @rtype:bool
        """
        self.screenshot()
        #
        if not (self.appear(self.I_CHECK_LOGIN_FORM) or self.appear(self.I_SA_NETEASE_GAME_LOGO)):
            logger.error("Unknown Page,%s %s Login Failed", accountInfo.character, accountInfo.svr)
            return False

        #
        isAccountLogon = False
        isCharacterSelected = False
        self.O_SA_ACCOUNT_ACCOUNT_SELECTED.keyword = accountInfo.account
        self.O_SA_LOGIN_FORM_USER_CENTER_ACCOUNT.keyword = accountInfo.account
        while 1:
            self.screenshot()
            # [AI-2026-12-11] 处于 选择服务器界面，点右上角 X 关闭全屏选择区域页。
            # 判定素材不变：标志1(未选中态,实测0.979)/标志2(选中态,实测0.939)各自都能命中「已有角色」按钮。
            # 关闭动作由点左侧空白 (50,70,60,360) 改为点右上角 X (C_SA_CLOSE_SELECT_SVR_PAGE)，
            # 老空白坐标在新版全屏页上是背景、关不掉，会反复命中再点、触发连点保护。
            if self.appear(self.I_SA_CHECK_SELECT_SVR_1) or self.appear(self.I_SA_CHECK_SELECT_SVR_2):
                self.click(self.C_SA_CLOSE_SELECT_SVR_PAGE)
                continue

            # 处于选择 苹果安卓界面
            if self.appear(self.I_SA_LOGIN_FORM_APPLE):
                btn = self.I_SA_LOGIN_FORM_ANDROID if accountInfo.apple_or_android else self.I_SA_LOGIN_FORM_APPLE
                self.ui_click_until_disappear(btn)
                isAccountLogon = True
                continue
            # 处于选择账号界面
            if self.appear(self.I_SA_NETEASE_GAME_LOGO) and not self.appear(self.I_SA_LOGIN_FORM_APPLE):
                if not accountInfo.account:
                    logger.error("param account is None,cannot switch account")
                    return False
                # 当前选择账号不是account
                if not self.ocr_appear(self.O_SA_ACCOUNT_ACCOUNT_SELECTED):
                    # 没有找到account
                    if not self.selectAccount(accountInfo):
                        self.ui_click_until_disappear(self.C_SA_LOGIN_FORM_ACCOUNT_CLOSE_BTN,
                                                      stop=self.I_SA_NETEASE_GAME_LOGO)
                        return False
                    # selectAccount 后更新图片
                    self.screenshot()
                self.ui_click(self.I_SA_ACCOUNT_LOGIN_BTN, stop=self.I_SA_LOGIN_FORM_APPLE, interval=1)
                continue
            # 在用户中心界面
            if self.appear(self.I_SA_SWITCH_ACCOUNT_BTN):
                # 如果当前已登录用户就是account
                ocrRes = self.O_SA_LOGIN_FORM_USER_CENTER_ACCOUNT.ocr_single(self.device.image)
                # NOTE 由于邮箱账号@符号极易被误识别为其他,故对账号信息做预处理 便于比对
                if (accountInfo.account is None) or accountInfo.account == "" or accountInfo.is_account_alias(ocrRes):
                    logger.info("current is the account we want:ocr result %s", ocrRes)
                    isAccountLogon = True
                    self.ui_click_until_disappear(self.C_SA_LOGIN_FORM_USER_CENTER_CLOSE_BTN, interval=1,
                                                  stop=self.I_SA_SWITCH_ACCOUNT_BTN)
                    continue
                #
                if self.ui_click(self.I_SA_SWITCH_ACCOUNT_BTN, self.I_SA_NETEASE_GAME_LOGO):
                    isAccountLogon = False
                    continue
                continue
            # 在游戏登录界面 不在用户中心 不在切换账号界面
            if not (self.appear(self.I_SA_NETEASE_GAME_LOGO) or self.appear(self.I_SA_SWITCH_ACCOUNT_BTN)):
                # 判断是否已经账号登录
                if not isAccountLogon:
                    self.click(self.C_SA_LOGIN_FORM_USER_CENTER)
                    continue

                # 已登录 查找对应角色
                # [AI-2026-11-10] 传入服务器名，用于同名角色（如两个 Yuu）消歧
                if not isCharacterSelected and self.switch_character(accountInfo.character, accountInfo.svr):
                    isCharacterSelected = True
                    continue
                break
            continue

        # 切换角色失败 /未找到该角色
        # [AI-2026-12-08] 删掉「按服务器名兜底」的 switch_svr 调用：它等的是老版选服面板的
        # I_SA_CHECK_SELECT_SVR_1，新版全屏「选择区域」页上永远匹配不到（实测最高 0.789 < 0.8），
        # 于是每 1.8 秒点一次「切换服务器」，点到第 10 次触发 GameTooManyClickError 重启游戏。
        # oas3 12-08 18:13~18:17 连挂 4 次、重启额度用满、脚本直接退出，就是走的这条路。
        # 它想做的「按服务器名定位」在 switch_character 的 _locate_by_svr 里已经做过，不再重复。
        # 现在找不到就直接返回 False，由调用方跳过这个号。
        if isAccountLogon and isCharacterSelected:
            # 成功登录账号 找到角色
            # self.ui_click_until_disappear(self.C_SA_LOGIN_FORM_ENTER_GAME_BTN, stop=self.I_CHECK_LOGIN_FORM)
            logger.info("character %s-%s account:%s %s login Success", accountInfo.character, accountInfo.svr,
                        accountInfo.account,
                        'Android' if accountInfo.apple_or_android else 'Apple')
            return True

        logger.error("character %s-%s account:%s %s login Failed", accountInfo.character, accountInfo.svr,
                     accountInfo.account,
                     'Android' if accountInfo.apple_or_android else 'Apple')
        return False

    def ui_click_until_disappear(self, click, interval: float = 1, stop: RuleImage | RuleGif = None):
        """
        重写原ui_click_until_disappear方法,增加stop参数
        点击一个按钮直到stop消失
        如果click为RuleOcr ,直接当作RuleClick点击,不会进行ocr识别,
        @param interval:
        @param click:
        @param stop:
        @type stop:
        @return:
        """
        if (isinstance(click, RuleImage) or isinstance(click, RuleGif)) and (stop is None):
            stop = click
        while 1:
            self.screenshot()
            if not self.appear(stop):
                break
            if isinstance(click, RuleImage) or isinstance(click, RuleGif):
                self.appear_then_click(click, interval=interval)
                continue
            elif isinstance(click, RuleClick):
                self.click(click, interval)
                continue
            elif isinstance(click, RuleOcr):
                self.click(click)
                continue
