# 听力排序的行序和答案来源

[听力排序原图](listening-order-brackets.jpg)要求按所听顺序给句子标上数字序号。栏目编号为「I.」，下方六个句子都没有印刷小题号，每句前各有一对填写括号。整题保留六个 `answers`，`index` 按印刷行从上到下取 1 到 6。首行括号中的手写数字 3 只帮助定位，该项的 `index` 仍是 1。

| 作答子问（`answer_stem`） | 行序（`index`） | 作答框（`answer_parts`） |
|---|---|---|
| With the help of Ms Liu, our school has changed a lot. | 1 | 第 1 行句子前的整对括号，覆盖括号和内部。 |
| Now we have two basketball teams and a school band. | 2 | 第 2 行句子前的整对括号，覆盖括号和内部。 |
| Our school is in the mountains. | 3 | 第 3 行句子前的整对括号，覆盖括号和内部。 |
| Ms Liu brings magic to our school. | 4 | 第 4 行句子前的整对括号，覆盖括号和内部。 |
| It used to be small and old. | 5 | 第 5 行句子前的整对括号，覆盖括号和内部。 |
| We all love our new and beautiful school! | 6 | 第 6 行句子前的整对括号，覆盖括号和内部。 |

只有这张试卷图时，无法确定录音顺序。六项 `standard_answer` 均填 `""`，把缺少录音或听读材料记入 `review.input_limitations`，逐项登记 `review.missing_answer_evidence`。若另有[答案卷](../answer-images.md)，先核实它给的是各行应填数字，还是按播放顺序排列的句子，再对应到各印刷行。
