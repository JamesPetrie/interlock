import pytest

from ilstack import messages as M
from ilstack.tokenizers import MockTokenizer

FMT = M.Format((90, 91), frozenset({98, 99}), 6)


def test_token_units_are_little_endian_and_nothing_else():
    assert M.encode([1, 0x0A0B0C0D]) == b"\x01\x00\x00\x00\x0D\x0C\x0B\x0A"
    assert M.decode(M.encode([1, 0x0A0B0C0D, 0xFFFFFFFF])) == [1, 0x0A0B0C0D, 0xFFFFFFFF]
    assert M.encode([]) == b"" and M.decode(b"") == []
    with pytest.raises(ValueError):
        M.decode(bytes(5))
    for bad in (-1, 1 << 32):
        with pytest.raises(ValueError):
            M.encode([bad])


def test_split_sizes():
    assert M.split(list(range(10)), 16) == [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]
    assert M.split(list(range(8)), 16) == [[0, 1, 2, 3], [4, 5, 6, 7]]       # the last one may be full
    assert M.split([], 16) == [[]]
    assert M.split([1], 17) == [[1]]                                         # whole units only
    with pytest.raises(ValueError):
        M.split([1], 3)


def test_split_moves_a_boundary_off_the_generation_prompt():
    s = (90, 91)
    # the boundary after 4 tokens would end right after 90 91: it moves one token earlier
    assert M.split([1, 2, 90, 91, 3, 4], 16, s) == [[1, 2, 90], [91, 3, 4]]
    # a suffix straddling a boundary is fine as it is
    assert M.split([1, 2, 3, 90, 91, 4], 16, s) == [[1, 2, 3, 90], [91, 4]]
    # every later boundary is checked too, and the last packet may end with it
    t = [1, 2, 90, 91, 3, 4, 5, 6, 90, 91]
    assert M.split(t, 16, s) == [[1, 2, 90], [91, 3, 4, 5], [6, 90, 91]]
    assert all(c[-2:] != list(s) for c in M.split(t, 16, s)[:-1])
    # a one-token suffix moves the boundary until it no longer ends with it
    assert M.split([1, 7, 7, 2, 3], 12, (7,)) == [[1], [7, 7, 2], [3]]
    with pytest.raises(ValueError):                                          # nowhere to put the boundary
        M.split([7, 7, 7], 4, (7,))


def test_request_completion():
    assert FMT.request_complete([1, 90, 91]) and FMT.request_complete([90, 91])
    assert not FMT.request_complete([1, 90]) and not FMT.request_complete([91, 90]) and not FMT.request_complete([])
    assert FMT.request_payloads([1, 2, 90, 91, 3, 90, 91], 16) == [M.encode([1, 2, 90]), M.encode([91, 3, 90, 91])]
    with pytest.raises(ValueError):
        FMT.request_payloads([1, 2, 3], 16)                                  # no generation prompt at the end


def test_response_completion_on_eos_and_at_max():
    assert FMT.response_complete([1, 98]) and FMT.response_complete([99])
    assert FMT.response_complete([1, 2, 3, 4, 5, 6])                         # max_new_tokens
    assert not FMT.response_complete([1, 2]) and not FMT.response_complete([98, 1]) and not FMT.response_complete([])
    with pytest.raises(ValueError):
        FMT.response_complete([1] * 7)                                       # past the max: no message
    assert FMT.finish([1, 99, 2, 98]) == [1, 99]                            # cut after the first EOS, which stays
    assert FMT.finish(list(range(10))) == [0, 1, 2, 3, 4, 5]                 # cut at the max
    assert FMT.finish([1, 2]) == [1, 2]                                      # short of both: incomplete
    assert FMT.finish_reason([1, 99]) == "stop" and FMT.finish_reason([1] * 6) == "length"
    assert FMT.finish_reason([1, 2, 3, 4, 5, 98]) == "stop"                  # EOS as the last allowed token
    assert FMT.response_payloads([1, 2, 3, 4, 5, 98], 16) == [M.encode([1, 2, 3, 4]), M.encode([5, 98])]
    with pytest.raises(ValueError):
        FMT.response_payloads([1, 2], 16)


def test_a_line_end_ends_a_response_only_after_text():
    fmt = M.Format((90, 91), frozenset({99}), 8, line_end=frozenset({10}), blank=frozenset({10, 11}))
    assert not fmt.response_complete([10]) and not fmt.response_complete([10, 11, 10])    # leading: no text yet
    assert not fmt.response_complete([10, 5]) and fmt.response_complete([10, 5, 10])
    assert fmt.response_complete([10, 99])                                                # EOS ends it anywhere
    assert fmt.finish([10, 11, 10, 5, 6, 10, 7, 10]) == [10, 11, 10, 5, 6, 10]            # the leading ones stay
    assert fmt.finish([10, 10, 99, 5]) == [10, 10, 99]
    assert fmt.finish([10] * 20) == [10] * 8 and fmt.response_complete([10] * 8)          # no text ever: the max
    assert fmt.finish_reason([10, 5, 10]) == "stop" and fmt.finish_reason([10]) == "length"
    assert M.decode(b"".join(fmt.response_payloads([10, 5, 10], 64))) == [10, 5, 10]      # all in the payload
    with pytest.raises(ValueError):
        fmt.response_payloads([10], 64)                                                   # a leading line end alone
    with pytest.raises(ValueError):
        M.Format((90,), frozenset({99}), 8, line_end=frozenset({10}))                     # a line end is a blank


def test_format_needs_all_three():
    for args in (((), {1}, 1), ((1,), set(), 1), ((1,), {1}, 0)):
        with pytest.raises(ValueError):
            M.Format(args[0], frozenset(args[1]), args[2])


def test_markers_come_from_the_tokenizer():
    tok = MockTokenizer()
    fmt = tok.format(32)
    assert list(fmt.suffix) == tok.encode("<assistant>") and fmt.eos == {MockTokenizer.EOS}
    assert tok.chat([{"role": "user", "content": "x"}]) == tok.encode("<user>x") + list(fmt.suffix)
    assert tok.decode(tok.encode("hi") + [MockTokenizer.EOS]) == "hi"       # EOS is no text

    class Odd(MockTokenizer):                                               # a template that rewrites, not appends
        def chat(self, messages, add_generation_prompt=True):
            return [1, 2] if add_generation_prompt else [3]
    with pytest.raises(ValueError):
        Odd().generation_suffix()


class _HfStub:
    """A HuggingFace-shaped tokenizer: BOS 1, EOS 2, a byte b as id b + 3."""
    eos_token_id = 2

    def __init__(self, chat_template=None):
        self.chat_template = chat_template

    def __call__(self, text, add_special_tokens=True):
        return {"input_ids": [1] * add_special_tokens + [b + 3 for b in text.encode()]}

    def __len__(self):
        return 259

    def decode(self, ids, skip_special_tokens=True):
        return bytes(i - 3 for i in ids if i > 2).decode(errors="replace")

    def apply_chat_template(self, messages, add_generation_prompt=True, tokenize=True):
        text = "".join(f"<{m['role']}>{m['content']}" for m in messages) + "<assistant>" * add_generation_prompt
        return self(text)["input_ids"]


def test_a_tokenizer_without_a_chat_template_gets_plain_prompts(monkeypatch):
    from ilstack import tokenizers as T
    ids = lambda text: [b + 3 for b in text.encode()]
    monkeypatch.setattr(T, "_load", lambda name: (_HfStub(), {2}))
    tok = T.HfTokenizer("base")
    fmt = tok.format(32)
    assert list(fmt.suffix) == ids("Answer:") and fmt.eos == {2} and fmt.line_end == set(ids("\n"))
    assert set(ids(" \t\n")) <= fmt.blank and not set(ids("6?A")) & fmt.blank       # whitespace is no text
    chat = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "2+2?"},
            {"role": "assistant", "content": "4\n"}, {"role": "user", "content": "3+3?"}]
    assert tok.chat(chat) == [1] + ids("Be brief.\nQuestion: 2+2?\nAnswer: 4\nQuestion: 3+3?\nAnswer:")
    assert fmt.request_complete(tok.chat(chat))
    # the answer is one line: the first newline after text ends it, the newlines and spaces ahead of it do not
    assert fmt.finish(ids("\n \n6\nQuestion:")) == ids("\n \n6\n") and fmt.finish_reason(ids("\n \n6\n")) == "stop"
    assert tok.decode(ids("\n \n6\n")) == "6" and tok.decode(ids("6\n7")) == "6\n7"
    with pytest.raises(ValueError):
        tok.chat([{"role": "tool", "content": "x"}])

    monkeypatch.setattr(T, "_load", lambda name: (_HfStub("a template"), {2}))      # a chat model keeps its template
    tok = T.HfTokenizer("chat")
    fmt = tok.format(32)
    assert fmt.eos == {2} and not fmt.line_end and not fmt.blank and list(fmt.suffix) == ids("<assistant>")
    assert tok.decode(ids("6\n")) == "6\n" and fmt.finish(ids("6\n7")) == ids("6\n7")
    assert tok.vocab_size() == 259 and MockTokenizer().vocab_size() == MockTokenizer.EOS + 1    # ids 0 up to it, less one


def test_packet_tokens_fills_the_packet_the_response_ends_in():
    fmt = M.Format((90, 91), frozenset({98, 99}), 12, packet_tokens=4)
    assert fmt.finish([1, 2, 99, 3, 4, 98, 5, 6]) == [1, 2, 99, 3]           # to the end of the first EOS's packet
    assert fmt.cut([1, 2, 99, 3]) == [1, 2, 99]                              # what the caller gets
    assert fmt.finish([1, 2, 3, 4, 99, 5, 98, 7, 8, 9]) == [1, 2, 3, 4, 99, 5, 98, 7]     # an EOS in the second packet
    assert fmt.finish([1, 2, 3, 99, 5, 6]) == [1, 2, 3, 99]                  # an EOS as a packet's last token
    assert fmt.finish(list(range(20))) == list(range(12)) and fmt.cut(list(range(12))) == list(range(12))
    assert fmt.response_complete([1, 2, 99, 3]) and fmt.response_complete(list(range(12)))
    assert not fmt.response_complete([1, 2, 99])                             # ended, the packet not full
    assert not fmt.response_complete([1, 2, 3, 4]) and not fmt.response_complete([])      # full, not ended
    assert fmt.response_payloads([1, 2, 3, 4, 5, 99, 6, 99], 64) == [M.encode([1, 2, 3, 4]), M.encode([5, 99, 6, 99])]
    assert fmt.finish_reason(fmt.cut([1, 2, 99, 3])) == "stop" and fmt.finish_reason(list(range(12))) == "length"
    with pytest.raises(ValueError):
        fmt.response_payloads(fmt.finish([1, 2, 99]), 64)                    # the engine stopped at the EOS
    with pytest.raises(ValueError):
        fmt.response_payloads([1, 2, 99, 3], 12)                             # a packet of 4 tokens does not fit
    with pytest.raises(ValueError):
        M.Format((90, 91), frozenset({99}), 10, packet_tokens=4)             # the max: a whole number of packets
    plain = M.Format((90,), frozenset({99}), 8, frozenset({10}), frozenset({10, 11}), packet_tokens=4)
    assert plain.finish([10, 5, 10, 6, 7, 10, 8, 9]) == [10, 5, 10, 6]       # a line end after text ends it as well
    assert plain.cut([10, 5, 10, 6]) == [10, 5, 10]
    assert MockTokenizer().format(8, 4).packet_tokens == 4 and not MockTokenizer().format(8).packet_tokens
