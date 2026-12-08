# 句子排序中的印刷行序与手写答案

[听力排序原图](listening-order-brackets.jpg)要求按所听顺序给句子标上数字序号。栏目编号为「I.」，下方六个句子都没有印刷小题号，每句前各有一对填写括号。整题保留六个 `answers`，`index` 按印刷行从上到下取 1 到 6。括号中能辨认的手写数字填入对应行的 `standard_answer`。

| 作答子问（`answer_stem`） | 标准答案（`standard_answer`） | 作答框（`answer_parts`） |
|---|---|---|
| With the help of Ms Liu, our school has changed a lot. | 3 | 第 1 行句子前的整对括号，覆盖括号和内部。 |
| Now we have two basketball teams and a school band. | 4 | 第 2 行句子前的整对括号，覆盖括号和内部。 |
| Our school is in the mountains. | 1 | 第 3 行句子前的整对括号，覆盖括号和内部。 |
| Ms Liu brings magic to our school. | 5 | 第 4 行句子前的整对括号，覆盖括号和内部。 |
| It used to be small and old. | 2 | 第 5 行句子前的整对括号，覆盖括号和内部。 |
| We all love our new and beautiful school! | 6 | 第 6 行句子前的整对括号，覆盖括号和内部。 |

首行的 `index` 是 1，括号里的手写答案是 3。按原图行序输出这六项。
