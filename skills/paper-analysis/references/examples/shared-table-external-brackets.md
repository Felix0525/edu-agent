# 共享听力表的题号对应表外括号

[第 13–15 题原图](shared-table-external-brackets.jpg)要求听短文并完成信息记录表。表内用印刷编号标出待补信息，表下每题另有同号选项和填写括号。整张表作为一份共享材料，三个作答项的 `material_ids` 都引用它。材料框覆盖表格四边，三个作答框分别覆盖表下各题的整对印刷括号。

| 作答子问（`answer_stem` 的表内提示） | 作答框（`answer_parts`） |
|---|---|
| 13. Exercise · Go to the ____ Club | 表下第 13 题题号左边的整对括号 |
| 14. Food · Eat unhealthy food　____ | 表下第 14 题题号左边的整对括号 |
| 15. Rest · Sleep ____ a day | 表下第 15 题题号左边的整对括号 |

三项均为选择题，每题自己的 A–C 选项归入该题的 `choice_options`。红色手写字母仅辅助定位。仅有此试卷图时，三项 `standard_answer` 均填 `""`。在 `review.input_limitations` 合并记录缺少听力材料，并逐项登记 `review.missing_answer_evidence`。若[答案卷](../answer-images.md)只明确给出第 14 题答案，按该答案填第 14 题，另两题仍缺依据时只对这两项登记空答案。
