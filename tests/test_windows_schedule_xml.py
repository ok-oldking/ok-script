"""
windows_schedule 计划任务 XML 生成测试。

覆盖 _generate_task_xml 的 Settings 部分：
机器休眠/关机期间错过的计划任务，应在机器恢复可用后自动补跑
（StartWhenAvailable = true，对应 GitHub issue #98）。

以及待机(S3)唤醒相关设置：
- WakeToRun = true：任务到点应请求 RTC 唤醒计算机，否则睡眠期间任务静默不执行
- StopIfGoingOnBatteries = false：运行途中切到电池不应中断任务
  （与已有的 DisallowStartIfOnBatteries = false 语义保持一致）
"""

from ok.util.windows_schedule import (
    WindowsScheduleManager,
    TriggerType,
)


def _build_manager():
    """构造一个不依赖真实 Windows 任务计划服务的管理器实例。"""
    return WindowsScheduleManager.__new__(WindowsScheduleManager)


def _generate(trigger_type: TriggerType, **kwargs) -> str:
    """调用 _generate_task_xml 生成 XML 字符串。"""
    manager = _build_manager()
    return manager._generate_task_xml(
        task_name="TestTask",
        task_index=1,
        trigger_type=trigger_type,
        **kwargs,
    )


def test_start_when_available_is_true():
    """错过计划时间的任务应在机器恢复后补跑（#98）。"""
    xml = _generate(TriggerType.DAILY)
    assert "<StartWhenAvailable>true</StartWhenAvailable>" in xml
    assert "<StartWhenAvailable>false</StartWhenAvailable>" not in xml


def test_start_when_available_true_for_all_trigger_types():
    """所有触发器类型生成的 XML 都应包含补跑设置。"""
    for trigger_type in TriggerType:
        xml = _generate(trigger_type)
        assert "<StartWhenAvailable>true</StartWhenAvailable>" in xml, \
            f"{trigger_type} 缺少 StartWhenAvailable=true"


def test_settings_section_well_formed():
    """Settings 块应保持合法的任务计划 XML 结构。"""
    xml = _generate(TriggerType.WEEKLY, start_hour=9, start_minute=30)
    assert "<Settings>" in xml and "</Settings>" in xml
    # Settings 块内 StartWhenAvailable 应成对出现（开/闭标签）且值为 true
    settings = xml.split("<Settings>")[1].split("</Settings>")[0]
    assert settings.count("StartWhenAvailable") == 2  # <tag> + </tag>
    assert "<StartWhenAvailable>true</StartWhenAvailable>" in settings


def test_wake_to_run_is_true():
    """任务到点应唤醒计算机，否则待机(S3)期间任务不会执行。"""
    xml = _generate(TriggerType.DAILY)
    assert "<WakeToRun>true</WakeToRun>" in xml
    assert "<WakeToRun>false</WakeToRun>" not in xml


def test_wake_to_run_true_for_all_trigger_types():
    """所有触发器类型都应带上唤醒设置，不能只在某一种触发器下生效。"""
    for trigger_type in TriggerType:
        xml = _generate(trigger_type)
        assert "<WakeToRun>true</WakeToRun>" in xml, \
            f"{trigger_type} 缺少 WakeToRun=true"


def test_stop_if_going_on_batteries_is_false():
    """切到电池供电时不应中断已运行的任务。

    DisallowStartIfOnBatteries 已经是 false，这里必须保持一致：
    允许在电池上启动却中途因切电池而停止，会打断长时间运行的自动化任务。
    """
    xml = _generate(TriggerType.DAILY)
    assert "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>" in xml
    assert "<StopIfGoingOnBatteries>true</StopIfGoingOnBatteries>" not in xml


def test_wake_settings_inside_settings_block():
    """唤醒相关设置必须位于 <Settings> 块内，放到外面 Task Scheduler 会拒绝。"""
    xml = _generate(TriggerType.DAILY)
    settings = xml.split("<Settings>")[1].split("</Settings>")[0]
    assert "<WakeToRun>true</WakeToRun>" in settings
    assert "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>" in settings

    # 结构合法性：Settings 片段应能被 XML 解析器接受
    import xml.etree.ElementTree as ET

    ET.fromstring(f"<Settings>{settings}</Settings>")
