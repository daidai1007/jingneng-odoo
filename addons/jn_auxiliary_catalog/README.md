# 京能机柜成本清单

在机柜详情展示按柜型归属的辅材、板材、喷塑和人工清单。公式柜的「板材清单」提供按规格试算的单件净重、数量、净重小计和整柜汇总。板件重量按原报价计算规则选取门型、固定材质及有效板厚。计价重量按同一批板件的净重乘废料系数后汇总。经验重量柜型仍展示原表整柜材料重量。

## 安装与资料导入

在配置了京能产品目录的 Odoo 中安装或升级 `jn_auxiliary_catalog`。销售人员可以查看辅材，销售主管还可以查看板材、喷塑和人工清单。若系统已安装参考价格模块，板材重量试算可从该产品的参考规格带入尺寸和材质。

在仓库根目录使用装有 `openpyxl` 的 Python 生成公司内部数据：

```text
python scripts/prepare-auxiliary-bom.py <辅材BOM清单.xlsx> jingneng/local/auxiliary-bom/bom.json
python scripts/prepare-cabinet-cost-lists.py <成本目录> jingneng/local/auxiliary-bom/cabinet-cost.json
python scripts/prepare-cabinet-weight-rules.py <报价规则bundle.json> <材质密度表.xlsx> jingneng/local/auxiliary-bom/plate-weight-rules.json
```

在目标数据库的 Odoo shell 中，选中目标公司，分别读取三个 JSON，核对导入结果后提交事务。重量规则文件使用原报价软件导出的结构化柜体材料规则包。页面显示导入版本，报价规则更新时可以重新导入。

```python
import json
from pathlib import Path

folder = Path("jingneng/local/auxiliary-bom")
products = env["product.template"]
cost_lines = env["jn.cabinet.cost.line"]

print(products._sync_jingneng_auxiliary_catalog(json.loads((folder / "bom.json").read_text(encoding="utf-8"))))
print(cost_lines._sync_cabinet_cost_lists(json.loads((folder / "cabinet-cost.json").read_text(encoding="utf-8"))))
cost_lines._import_cabinet_weight_rules(json.loads((folder / "plate-weight-rules.json").read_text(encoding="utf-8")))
env.cr.commit()
```

试算针对标准柜体板件，结果按每柜展示。参考清单、规则和密度通过本地资料导入，试算过程无需调用报价单保存接口。生成文件位于 Git 忽略的 `jingneng/local`。
