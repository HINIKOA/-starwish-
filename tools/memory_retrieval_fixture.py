"""Synthetic Chinese and mixed-language relevance judgments for retrieval benchmarks."""
from __future__ import annotations

import random

# Independent facts, rather than assigning relevance after observing search results.
FACTS = [
    ("atlas", "Atlas-17 发版", "Atlas-17 发版前须校验 Windows 安装包的 SHA-256，失败就撤下下载入口。"),
    ("heater", "冬季外出衣物", "大风降温时，她出门会穿羽绒服；室内温度正常时不用添衣。"),
    ("meeting", "周会记录", "纸灯项目的例会排到每周星期四上午十点，主持人请大家先看议程。"),
    ("watering", "苔藓照料", "苔藓实验柜里的培养盘只有表层明显变干时才喷水；不要天天浇。"),
    ("sensor", "设备报警原文", "风扇坏时，控制板会报 fan:pwm=70%/retry#04，先检查接线而非重置系统。"),
    ("sled", "雪地测试", "雪橇运输测试的箱子必须绑两条橙色扎带，钥匙留在起点值班柜。"),
    ("poetry", "作品内部约定", "《松汀邮局》雨夜回执系蓝绳；不另盖印。"),
    ("sequel", "外传内部约定", "《松汀邮局外传》雨夜回执系白绳；不另盖印。"),
    ("relation1", "河岸项目依赖", "河岸录入项目的湿度校准依赖纸船传感器，而不是栈桥控制器。"),
    ("relation2", "纸船传感器维护", "纸船传感器由晴岚队维护，远程固件升级前需要保留回退镜像。"),
    ("timeline1", "雾港计划第一阶段", "雾港计划最初每天手工登记货单，工具还没有批量上传入口。"),
    ("timeline2", "雾港计划第二阶段", "雾港计划第二期支持整表上传，但需要人工复核异常行。"),
    ("timeline3", "雾港计划第三阶段", "雾港计划最后升级为异常行自动预警，正常条目不再逐行检查。"),
    ("scoped", "范围内的班次", "项目 Cedar-42 的默认值班地点在南塔。"),
    ("unscoped", "另一个会话的班次", "项目 Cedar-42 的默认值班地点在北塔。"),
    ("distractor", "校验对照", "Atlas-18 是测试文档代号，对证书签名和正式安装包没有规定。"),
    ("otherheater", "回收衣物", "仓库回收了三件羽绒服，它们已经使用报废，不再穿出去。"),
    ("otherplants", "浇花旧记录", "百合需要定期浇水，但这个记录不适用于苔藓培养柜。"),
]

# category, query, all relevant facts, optional existing Codex session scope
JUDGMENTS = [
    ("literal", "Atlas-17 发版", ("atlas",), None),
    ("literal", "雪橇运输测试", ("sled",), None),
    ("literal", "纸灯项目", ("meeting",), None),
    ("literal", "《松汀邮局》雨夜回执系什么绳？", ("poetry",), None),
    ("literal", "《松汀邮局外传》雨夜回执系什么绳？", ("sequel",), None),
    ("substring", "fan:pwm=70%/retry#04", ("sensor",), None),
    ("substring", "70%/retry", ("sensor",), None),
    ("substring", "SHA-256", ("atlas",), None),
    ("paraphrase", "寒潮天去户外穿哪类御寒外套？", ("heater",), None),
    ("paraphrase", "育苗盒里的青苔什么情况下才补水？", ("watering",), None),
    ("paraphrase", "纸灯的定期碰头会约在哪一天几点？", ("meeting",), None),
    ("paraphrase", "设备散热异常时优先排查哪些硬件问题？", ("sensor",), None),
    ("negative", "木卫三采样器的设计轨道周期是多少？", (), None),
    ("negative", "《松汀邮局》邮差的银行卡密码是什么？", (), None),
    ("negative", "水稻可以靠外接蓄电池进行光合作用吗？", (), None),
    ("negative", "Atlas-99 的生产许可证由哪个机构批准？", (), None),
    ("negative", "雾港港主的私人保险单保额是多少？", (), None),
    ("scope", "Cedar-42", ("scoped",), "bench-target"),
    ("scope", "Cedar-42", ("unscoped",), "bench-other"),
    ("relation", "河岸录入项目依赖的设备由哪支团队维护？", ("relation1", "relation2"), None),
    ("summary", "雾港计划三期从人工登记到异常预警经历了什么？",
     ("timeline1", "timeline2", "timeline3"), None),
]

_TOPICS = (
    ("盐壳材料", "孔隙样片", "盐雾试验", "折射率"),
    ("晨露陶坊", "陶釉样本", "温度复验", "收缩率"),
    ("灰鹭灯塔", "灯管支架", "巡航记录", "回声"),
    ("沙洲乐队", "弦乐排练", "音准复测", "拍号"),
    ("晴石天文台", "镜面蒙版", "观测校准", "光通量"),
    ("鹿苑苗圃", "红枫枝条", "嫁接复验", "芽数"),
    ("钟鼓织坊", "棉麻色卡", "湿度留样", "织纹"),
    ("蒲桥修缮站", "木梁节点", "载荷筛查", "挠度"),
    ("星砂实验室", "玻璃滤片", "偏振复测", "通带"),
    ("蓝桐工坊", "竹纤维纸板", "耐压检查", "变形量"),
)


def filler(seed: int):
    rng = random.Random(seed)
    for sequence in range(1, 10**8):
        name, subject, experiment, metric = rng.choice(_TOPICS)
        sample, reference = rng.randrange(8, 500), rng.randrange(100, 900)
        title = f"{name}档案批次 {sequence:07d}"
        body = (
            f"{title}。这批{subject}按编号排好，等待{experiment}。使用样本{sample}号与参考件{reference}号，"
            f"登记员独立检查两份表格，分别记录{metric}和重复采样的差值。机器中途停顿时，不可把上一件的数值抄到下一行。"
            "每轮完毕后，把工位还原到约定的初始状态。负责人要求保留原始读数，任何带单位的换算都另列一栏。"
            f"复核记录：先比对{subject}的编号，再确认{experiment}是否按照顺序完成。光线或摆放有变化时，"
            f"在备注里注明位置，不用简单地把{metric}偏差归到设备故障。旁边台账只记交接时间，不作为样本判定依据。"
        )
        yield title, body
