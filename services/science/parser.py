"""Transform mathematical tokens with SymPy, then construct them with the restricted AST."""

from io import StringIO
import re
from string import ascii_lowercase
from tokenize import ENDMARKER, NAME, NEWLINE, NL, NUMBER, OP, TokenError, generate_tokens

import sympy as sp
from sympy.parsing.sympy_parser import convert_xor, implicit_multiplication, stringify_expr

from services.computation.expressions import CONSTANTS, FUNCTIONS, SYMBOLS, parse as construct

_GREEK = dict(zip("αβγδεθλμρωφ", "alpha beta gamma delta epsilon theta lambda mu rho omega phi".split()))
_SYMBOLS = {**{name: sp.Symbol(name, real=True) for name in ascii_lowercase if name != "e"},
            **SYMBOLS, **{name: sp.Symbol(name, real=True) for name in _GREEK.values() if name != "lambda"},
            "lam": sp.Symbol("lam", real=True)}
_GREEK["λ"] = "lam"
_UNICODE = str.maketrans({"−": "-", "–": "-", "×": "*", "⋅": "*", "·": "*", "÷": "/", "π": " pi ",
                          "∞": "oo", "≤": "<=", "≥": ">=", "≠": "!=", "→": "->",
                          "（": "(", "）": ")", **{key: f" {name} " for key, name in _GREEK.items()}})
_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_SMALL = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_NUMBERS = {**{word: i for i, word in enumerate(_SMALL)}, **{word: 20 + i * 10 for i, word in enumerate(_TENS)}}
_NUMBER_WORD = r"(?:" + "|".join([*_NUMBERS, "hundred", "thousand", "point"]) + r")"
_NUMBER_PHRASE = re.compile(rf"\b{_NUMBER_WORD}(?:(?:[ -]|\s+and\s+){_NUMBER_WORD})*\b", re.I)
_SPOKEN = (
    (r"to the power of|raised to(?: the power of)?", "^"),
    (r"squared|to the second power", "^2"),
    (r"cubed|to the third power", "^3"),
    (r"(?:is )?(?:less than or equal to|at most)", "<="),
    (r"(?:is )?(?:greater than or equal to|at least)", ">="),
    (r"is (?:equal to|equals)|equals(?: to)?|equal to", "="),
    (r"(?:is )?less than", "<"),
    (r"(?:is )?greater than", ">"),
    (r"(?:multiplied by|times)", "*"),
    (r"(?:divided by|over)", "/"),
    (r"plus", "+"),
    (r"minus|negative", "-"),
    (r"degrees?", "°"),
    (r"(?:positive )?infinity", "oo"),
    (r"approaches|tends to", "->"),
    (r"open (?:parenthesis|parentheses|bracket)", "("),
    (r"close (?:parenthesis|parentheses|bracket)", ")"),
)
_ATOM = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+|[a-z]+)°?"


class Clarify(ValueError):
    """The owner can disambiguate by submitting the explicit interpretation."""


def _numbers(match):
    words = match[0].lower().replace("-", " ").split()
    whole, group, decimal, fraction, last = 0, 0, False, "", None
    for word in words:
        if word == "and":
            continue
        if word == "point":
            if decimal:
                raise Clarify(f"I understood: {match[0]}. Where is the decimal point?")
            decimal = True
        elif decimal:
            if word not in _SMALL[:10]:
                raise ValueError("Say decimal digits separately or use numerals.")
            fraction += str(_NUMBERS[word])
        elif word == "hundred" and 1 <= group <= 9:
            group *= 100
        elif word == "thousand" and group and not whole:
            whole, group = group * 1000, 0
        elif word in _NUMBERS and (last is None or last in {"hundred", "thousand"}
                                   or last in _TENS and word in _SMALL[1:10]):
            group += _NUMBERS[word]
        else:
            raise Clarify(f"I understood: {match[0]}. Which number or operator did you mean?")
        last = word
    if decimal and not fraction:
        raise ValueError("The spoken decimal needs digits after point.")
    return str(whole + group) + ("." + fraction if decimal else "")


def normalize(text: str) -> str:
    text = text.strip().rstrip("?!").strip()
    text = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+", lambda m: "^(" + m[0].translate(_SUPERSCRIPT) + ")", text)
    text = text.translate(_UNICODE)
    text = re.sub(r"\b([xyz]) (double )?prime\b", lambda m: m[1].lower() + ("''" if m[2] else "'"), text, flags=re.I)
    text = spoken_numbers(text)
    for phrase, replacement in _SPOKEN:
        text = re.sub(rf"\b(?:{phrase})\b", replacement, text, flags=re.I)
    text = re.sub(r"\s*(\^\s*[23](?!\d)|°)", r"\1", text)
    return text.strip()


def spoken_numbers(text):
    return _NUMBER_PHRASE.sub(_numbers, text)


def _function_words(source):
    words = {"square root": "sqrt", "sine": "sin", "cosine": "cos", "tangent": "tan",
             "natural log": "ln", "absolute value": "abs"}
    for phrase, name in words.items():
        pattern = rf"\b{phrase}\s+of\s+({_ATOM})(?![a-z0-9_.])"
        match = re.search(pattern, source, re.I)
        if match and re.match(r"\s*(?:[-+*/^()]|[a-zA-Z0-9])", source[match.end():]):
            draft = source[:match.start()] + f"{name}({match[1]})" + source[match.end():]
            raise Clarify(f"I understood: {draft}. Where should the argument of {name} end? Use parentheses.")
        source = re.sub(pattern, rf"{name}(\1)", source, flags=re.I)
        source = re.sub(rf"\b{phrase}\s+of\s*(?=\()", name, source, flags=re.I)
    return source


def _number_adjacency(tokens, local_dict, global_dict):
    result = []
    for current, next_token in zip(tokens, tokens[1:]):
        result.append(current)
        if ((current[0] == NUMBER and (next_token[0] == NAME or next_token == (OP, "(")))
                or (current == (OP, ")") and next_token[0] == NUMBER)):
            result.append((OP, "*"))
    return result + tokens[-1:]


def _transform(source, names):
    allowed_names = names.keys() | CONSTANTS.keys() | FUNCTIONS.keys()
    try:
        tokens = list(generate_tokens(StringIO(source).readline))
        for index, token in enumerate(tokens):
            if token.type == NAME and token.string in allowed_names:
                continue
            if token.type == NUMBER and re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", token.string):
                before, after = tokens[index - 1], tokens[index + 1]
                if after.type == NUMBER:
                    raise Clarify(f"I understood: {source}. Which operator goes between the adjacent numbers?")
                if before.string == "/" and (after.type == NAME or after.string == "("):
                    raise Clarify(f"I understood: {source}. What belongs in the denominator? Use parentheses or an explicit *.")
                continue
            if token.type == OP and token.string in {"+", "-", "*", "**", "/", "^", "(", ")", "[", "]", ","}:
                continue
            if token.type not in {ENDMARKER, NEWLINE, NL}:
                raise ValueError(f"Unsupported mathematical token: {token.string!r}.")
        return stringify_expr(source, FUNCTIONS, {}, (convert_xor, _number_adjacency, implicit_multiplication))
    except (TokenError, TypeError, IndexError) as error:
        raise ValueError("Check the expression's parentheses, brackets and operators.") from error


def _degrees(source):
    if re.search(r"°\s*°", source):
        raise ValueError("Use one degree sign per angle.")
    while "°" in source:
        marker = source.index("°")
        left = source[:marker].rstrip()
        if left.endswith(")"):
            depth = 1
            start = len(left) - 2
            while start >= 0 and depth:
                depth += int(left[start] == ")") - int(left[start] == "(")
                start -= 1
            start += 1
            if depth:
                raise ValueError("Check the parentheses before the degree sign.")
            if match := re.search(r"[a-zA-Z]+$", left[:start]):
                if match[0] in FUNCTIONS:
                    start = match.start()
        else:
            match = re.search(r"(?:[a-zA-Z_][a-zA-Z0-9_]*|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$", left)
            if not match:
                raise ValueError("A degree sign follows a number, symbol or parenthesized expression.")
            start = match.start()
        source = f"{left[:start]}(({left[start:]})*pi/180){source[marker + 1:]}"
    return source


def parse(source, *, lists=False, infinity=False, preserve=False, names=None):
    names = _SYMBOLS if names is None else names
    source = _function_words(normalize(source))
    bare_trig = rf"\b(sin|cos|tan)\s+({_ATOM})(?![a-z0-9_.])"
    if re.search(bare_trig + r"\s*(?:\^|[a-zA-Z0-9(])", source):
        raise Clarify(f"I understood: {source}. What belongs inside the function? Use parentheses.")
    source = re.sub(bare_trig, r"\1(\2)", source)
    if not source or len(source) > 512:
        raise ValueError("Expressions must contain 1-512 characters.")
    return construct(_transform(_degrees(source), names), lists=lists, infinity=infinity, preserve=preserve, names=names)


def variable(name):
    name = name.translate(_UNICODE).strip()
    if name not in _SYMBOLS:
        raise ValueError(f"Unknown variable: {name}.")
    return _SYMBOLS[name]
