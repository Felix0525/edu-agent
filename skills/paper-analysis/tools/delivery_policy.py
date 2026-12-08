"""定义正式交付档位及可选定位框的参数。"""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class DeliveryPolicy:
    """在证据采集前确定本轮验收档位和几何交付范围。"""

    delivery_mode: str = "advanced"
    question_boxes: bool = True
    material_boxes: bool = True

    @classmethod
    def from_args(cls, args):
        """读取命令参数，未指定时沿用原有高级交付和全套框。"""
        return cls(args.delivery_mode, args.question_boxes, args.material_boxes)

    def record(self):
        """生成复核绑定、导出状态和宿主可以核验的参数值。"""
        return asdict(self)

    def flags(self):
        """给模型或脚本生成可重复使用的显式命令参数。"""
        flags = ["--delivery-mode", self.delivery_mode]
        if not self.question_boxes:
            flags.append("--no-question-boxes")
        if not self.material_boxes:
            flags.append("--no-material-boxes")
        return flags


DEFAULT_DELIVERY = DeliveryPolicy()


def add_delivery_options(parser):
    """给验收工具和宿主启动器提供同一组可选参数。"""
    parser.add_argument("--delivery-mode", choices=("low", "advanced"), default="advanced",
                        help="验收档位，默认高级交付")
    parser.add_argument("--no-question-boxes", dest="question_boxes", action="store_false",
                        help="省略题干框，保留题干文字和题图")
    parser.add_argument("--no-material-boxes", dest="material_boxes", action="store_false",
                        help="省略材料框，保留材料正文和引用")
