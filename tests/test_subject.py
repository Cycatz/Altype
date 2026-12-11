from altype.model import Request, Subject


def apply(req: Request, edit) -> str:
    """What the text becomes after a front end applies `edit`."""
    if edit.mode == "selection":
        return req.before + edit.text
    before = req.before  # mode composing: the composing text is cleared first
    return before[: len(before) - edit.delete] + edit.text


def test_last_sentence_keeps_space_after_it():
    req = Request(before="Hi there. I can't 失眠 tonight ")
    s = Subject(req)
    assert s.text == "I can't 失眠 tonight"
    assert apply(req, s.sentence.edit("I couldn't sleep.")) == "Hi there. I couldn't sleep. "


def test_words_split_chinese_with_icu():
    s = Subject(Request(before="我今天晚上又失眠了"))
    assert [w.text for w in s.words] == ["我", "今天", "晚上", "又", "失眠", "了"]


def test_replacing_a_middle_word_types_the_rest_back():
    req = Request(before="我今天晚上又失眠了")
    s = Subject(req)
    target = s.words_target(-2, -2)
    assert target.text == "失眠"
    assert apply(req, target.edit("insomnia")) == "我今天晚上又insomnia了"


def test_composing_text_is_part_of_the_subject():
    req = Request(before="Done. 我今天", composing="失眠了")
    s = Subject(req)
    assert s.text == "我今天失眠了"
    edit = s.sentence.edit("I can't sleep.")
    assert edit.mode == "composing"
    assert apply(req, edit) == "Done. I can't sleep."
    # A word inside the composing text deletes nothing committed.
    word = s.words_target(-2, -2)
    assert word.edit("insomnia").delete == 0
    assert word.edit("insomnia").text == "insomnia了"


def test_selection_wins_over_the_sentence():
    req = Request(before="whatever", selection=" Wait me ")
    s = Subject(req)
    assert s.text == "Wait me"
    assert s.main.edit("Wait for me").mode == "selection"


def test_empty_text_has_no_subject():
    s = Subject(Request(before="   "))
    assert s.main is None and s.word is None and s.text == ""


def test_lowercase_after_a_period_starts_a_sentence():
    from altype.model import TextSettings

    chat = Request(before="sounds good. see you tmr. i'll bring it")
    assert Subject(chat).text == "i'll bring it"
    assert Subject(chat, text=TextSettings(split_lowercase=False)).text == chat.before
    assert Subject(Request(before="use a cache, e.g. redis")).text == "use a cache, e.g. redis"
    mine = TextSettings(abbreviations=("btw",))
    assert Subject(Request(before="ok btw. that one"), text=mine).text == "ok btw. that one"
    assert Subject(Request(before="a cache, e.g. redis"), text=mine).text == "redis"


def test_context_is_the_text_before_the_subject():
    s = Subject(Request(before="sounds good. see you tmr. i'll bring it"))
    assert s.context(300) == "sounds good. see you tmr."
    assert s.context(12) == "you tmr."  # cut at a word
    assert s.context(0) == ""
    assert Subject(Request(before="just one")).context(300) == ""


def test_part_of_the_sentence():
    req = Request(before="Ok. I will wait you here ")
    s = Subject(req)
    start = s.text.index("wait you")
    target = s.part(start, start + len("wait you"))
    assert apply(req, target.edit("wait for you")) == "Ok. I will wait for you here "
    sel = Request(before="x", selection="I will wait you")
    t = Subject(sel).part(7, 15)
    assert t.edit("wait for you").text == "I will wait for you" and t.mode == "selection"


def test_primary_selection_is_the_subject_and_picks_insert():
    req = Request(before="see: ", primary="  ubiquitous computing ")
    s = Subject(req)
    assert s.from_primary and s.text == "ubiquitous computing"
    assert [w.text for w in s.words] == ["ubiquitous", "computing"]
    assert s.main.edit("everywhere computing").text == "everywhere computing"
    assert s.main.edit("x").delete == 0  # nothing is deleted: it is typed at the cursor
    assert s.words_target(-1, -1).edit("x").delete == 0
    assert s.context(300) == ""
    # A selection in the field you type in comes first.
    assert Subject(Request(selection="mine", primary="other")).text == "mine"


def test_line_keeps_question_marks_and_dots_inside():
    req = Request(before="First line.\nwe waited ? the beach ... ok ")
    s = Subject(req)
    assert s.sentence.text != "we waited ? the beach ... ok"  # the sentence rule splits it
    assert s.line.text == "we waited ? the beach ... ok"
    assert apply(req, s.line.edit("we waited on the beach")) == "First line.\nwe waited on the beach "


def test_sub_target_replaces_only_part_and_types_the_rest_back():
    req = Request(before="Hi. we waited ? the beach. ")
    line = Subject(req).line
    assert line.text == "Hi. we waited ? the beach."
    part = line.sub(14, 15)
    assert part.text == "?"
    assert apply(req, part.edit("on")) == "Hi. we waited on the beach. "
    assert line.sub(3, 99) is None


def test_sub_target_in_a_selection_keeps_the_rest_of_it():
    s = Subject(Request(before="x", selection="sandy ? here"))
    part = s.selection.sub(6, 7)
    edit = part.edit("beach")
    assert edit.mode == "selection"
    assert edit.text == "sandy beach here"


def test_sub_target_in_composing_text():
    req = Request(before="Done. 我今天", composing="失眠了")
    line = Subject(req).line
    assert line.text == "Done. 我今天失眠了"
    # Starts in committed text: deletes from there, retypes the rest.
    assert apply(req, line.sub(6, 9).edit("今晚")) == "Done. 今晚失眠了"
    # Starts in the composing text: deletes nothing committed.
    edit = line.sub(9, 11).edit("睡不著")
    assert edit.delete == 0
    assert apply(req, edit) == "Done. 我今天睡不著了"
