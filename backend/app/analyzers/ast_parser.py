import ast
import io
import tokenize
from typing import Optional, Tuple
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

    @staticmethod
    def _validate_bracket_nesting(code: str, max_depth: int) -> Optional[SyntaxErrorInfo]:
        depth = 0
        openers = {"(", "[", "{"}
        closers = {")", "]", "}"}
        lines = code.splitlines()

        try:
            tokens = tokenize.generate_tokens(io.StringIO(code).readline)
            for tok_type, tok_string, start, _, _ in tokens:
                if tok_type in (
                    tokenize.STRING,
                    tokenize.COMMENT,
                    tokenize.NL,
                    tokenize.NEWLINE,
                    tokenize.ENCODING,
                    tokenize.ENDMARKER,
                ):
                    continue
                if tok_type == tokenize.OP:
                    if tok_string in openers:
                        depth += 1
                        if depth > max_depth:
                            line_no = start[0] or 1
                            snippet = lines[line_no - 1] if 1 <= line_no <= len(lines) else None
                            return SyntaxErrorInfo(
                                line=line_no,
                                column=(start[1] or 0) + 1,
                                message=f"Bracket nesting depth exceeded limit ({max_depth} levels).",
                                snippet=snippet,
                            )
                    elif tok_string in closers:
                        depth = max(0, depth - 1)
        except (tokenize.TokenError, IndentationError) as e:
            lineno = getattr(e, "lineno", None)
            if not lineno and hasattr(e, "args") and len(e.args) >= 2 and isinstance(e.args[1], tuple):
                lineno = e.args[1][0]
            line_no = lineno if isinstance(lineno, int) and lineno >= 1 else 1
            snippet = lines[line_no - 1] if 1 <= line_no <= len(lines) else None
            msg = e.args[0] if getattr(e, "args", None) else str(e)
            return SyntaxErrorInfo(
                line=line_no,
                column=1,
                message=f"Invalid or incomplete token structure: {msg}",
                snippet=snippet,
            )

        return None

    @staticmethod
    def parse_code(code: str) -> Tuple[Optional[ast.AST], Optional[SyntaxErrorInfo]]:
        # Tier 1: Pre-parse source boundary checks
        try:
            encoded = code.encode("utf-8")
        except UnicodeEncodeError:
            return None, SyntaxErrorInfo(
                line=1,
                column=1,
                message="Source code contains characters that cannot be encoded as UTF-8.",
                snippet=None
            )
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

        # Tier 2: Parser-stage execution with recoverable exception handling
        try:
            tree = ast.parse(code)

            # Tier 3: Post-parse AST validation using strictly bounded iterative traversal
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