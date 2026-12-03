import ast
import io
import tokenize
from typing import List, Optional, Tuple
from app.schemas.analysis import SyntaxErrorInfo
from app.core.config import settings


class SafeASTParser:
    """Safely parses Python source code into an AST without execution, enforcing strict resource boundaries."""

    MAX_CODE_BYTES: int = 100_000
    MAX_CODE_LENGTH_BYTES: int = 100_000
    MAX_CODE_LINES: int = 3_000
    MAX_AST_NODES: int = 10_000
    MAX_AST_DEPTH: int = 200
    MAX_BRACKET_NESTING_DEPTH: int = 128

    _OPENERS = {"(": ")", "[": "]", "{": "}"}
    _CLOSERS = {")", "]", "}"}
    _IGNORED_TOKENS = {
        tokenize.STRING,
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
        tokenize.INDENT,
        tokenize.DEDENT,
    }

    @staticmethod
    def _line_snippet(lines: List[str], line_no: int) -> Optional[str]:
        if 1 <= line_no <= len(lines):
            return lines[line_no - 1]
        return None

    @classmethod
    def _validate_bracket_nesting(cls, code: str, max_depth: int) -> Optional[SyntaxErrorInfo]:
        lines = code.splitlines()
        stack: List[Tuple[str, int, int]] = []

        try:
            tokens = tokenize.generate_tokens(io.StringIO(code).readline)
            for tok_type, tok_string, start, _, _ in tokens:
                if tok_type in cls._IGNORED_TOKENS:
                    continue
                if tok_type == tokenize.OP:
                    line_no = start[0] or 1
                    col_no = (start[1] or 0) + 1

                    if tok_string in cls._OPENERS:
                        stack.append((cls._OPENERS[tok_string], line_no, col_no))
                        if len(stack) > max_depth:
                            return SyntaxErrorInfo(
                                line=line_no,
                                column=col_no,
                                message=f"Bracket nesting depth ({len(stack)}) exceeded maximum allowed ({max_depth}).",
                                snippet=cls._line_snippet(lines, line_no),
                            )
                    elif tok_string in cls._CLOSERS:
                        if not stack:
                            return SyntaxErrorInfo(
                                line=line_no,
                                column=col_no,
                                message=f"Unmatched closing delimiter '{tok_string}'.",
                                snippet=cls._line_snippet(lines, line_no),
                            )
                        expected_closer, _, _ = stack[-1]
                        if tok_string != expected_closer:
                            return SyntaxErrorInfo(
                                line=line_no,
                                column=col_no,
                                message=f"Mismatched closing delimiter '{tok_string}'; expected '{expected_closer}'.",
                                snippet=cls._line_snippet(lines, line_no),
                            )
                        stack.pop()
        except (tokenize.TokenError, IndentationError) as exc:
            lineno = getattr(exc, "lineno", None)
            if not lineno and hasattr(exc, "args") and len(exc.args) >= 2 and isinstance(exc.args[1], tuple):
                lineno = exc.args[1][0]
            line_no = lineno if isinstance(lineno, int) and lineno >= 1 else 1
            msg = exc.args[0] if getattr(exc, "args", None) else str(exc)
            return SyntaxErrorInfo(
                line=line_no,
                column=1,
                message=f"Invalid or incomplete token structure: {msg}",
                snippet=cls._line_snippet(lines, line_no),
            )

        return None

    @staticmethod
    def parse_code(code: str) -> Tuple[Optional[ast.AST], Optional[SyntaxErrorInfo]]:
        encoded = code.encode("utf-8")
        max_bytes = getattr(settings, "MAX_CODE_LENGTH_BYTES", SafeASTParser.MAX_CODE_BYTES)
        if len(encoded) > max_bytes:
            return None, SyntaxErrorInfo(
                line=1,
                column=1,
                message=f"Source code exceeds maximum allowed size ({max_bytes} bytes).",
                snippet=code[:100] + "..."
            )

        line_count = len(code.splitlines())
        max_lines = getattr(settings, "MAX_CODE_LINES", SafeASTParser.MAX_CODE_LINES)
        if line_count > max_lines:
            return None, SyntaxErrorInfo(
                line=1,
                column=1,
                message=f"Source code exceeds maximum allowed line count ({max_lines} lines).",
                snippet=f"{line_count} lines"
            )

        max_nesting = getattr(settings, "MAX_BRACKET_NESTING_DEPTH", SafeASTParser.MAX_BRACKET_NESTING_DEPTH)
        nesting_err = SafeASTParser._validate_bracket_nesting(code, max_nesting)
        if nesting_err is not None:
            return None, nesting_err

        try:
            tree = ast.parse(code)

            node_count = 0
            stack = [(tree, 1)]

            while stack:
                curr_node, curr_depth = stack.pop()
                node_count += 1

                if node_count > SafeASTParser.MAX_AST_NODES:
                    raise ValueError(f"AST node count exceeded limit ({SafeASTParser.MAX_AST_NODES} nodes).")
                if curr_depth > SafeASTParser.MAX_AST_DEPTH:
                    raise RecursionError(f"AST nesting depth exceeded limit ({SafeASTParser.MAX_AST_DEPTH} levels).")

                for child in ast.iter_child_nodes(curr_node):
                    stack.append((child, curr_depth + 1))

            return tree, None

        except (ValueError, RecursionError) as e:
            return None, SyntaxErrorInfo(
                line=1,
                column=1,
                message=f"Static analysis resource limit reached: {str(e)}",
                snippet=None
            )
        except (MemoryError, TypeError) as e:
            return None, SyntaxErrorInfo(
                line=1,
                column=1,
                message=f"Static analysis resource or type constraint failure: {str(e)}",
                snippet=None
            )
        except SyntaxError as e:
            snippet = None
            lines = code.splitlines()
            if e.lineno and 1 <= e.lineno <= len(lines):
                snippet = lines[e.lineno - 1]

            return None, SyntaxErrorInfo(
                line=e.lineno or 1,
                column=e.offset or 1,
                message=str(e.msg) if hasattr(e, 'msg') and e.msg else str(e),
                snippet=snippet
            )
        except Exception as e:
            return None, SyntaxErrorInfo(
                line=1,
                column=1,
                message=f"Failed to parse source: {str(e)}",
                snippet=None
            )
