import ast
import io
import tokenize
from typing import Optional, Tuple
from app.schemas.analysis import SyntaxErrorInfo
from app.core.config import settings

_OPEN_DELIMITERS = {"(": ")", "[": "]", "{": "}"}
_CLOSE_DELIMITERS = {")", "]", "}"}


class SafeASTParser:
    """Safely parses Python source code into an AST without execution, enforcing strict resource boundaries."""

    MAX_CODE_BYTES: int = 100_000
    MAX_CODE_LENGTH_BYTES: int = 100_000
    MAX_CODE_LINES: int = 3_000
    MAX_BRACKET_NESTING: int = 128
    MAX_AST_NODES: int = 10_000
    MAX_AST_DEPTH: int = 200

    @staticmethod
    def _check_nesting_depth(code: str, max_nesting: int) -> Optional[SyntaxErrorInfo]:
        """Scan delimiter nesting with Python's tokenizer before invoking ast.parse().

        Strings and comments are ignored by the tokenizer, preventing false positives
        while protecting CPython's parser from pathological bracket nesting.
        """
        depth = 0
        lines = code.splitlines()
        try:
            for tok in tokenize.generate_tokens(io.StringIO(code).readline):
                if tok.type != tokenize.OP:
                    continue
                if tok.string in _OPEN_DELIMITERS:
                    depth += 1
                    if depth > max_nesting:
                        line_no, col_no = tok.start
                        snippet = lines[line_no - 1] if 1 <= line_no <= len(lines) else None
                        return SyntaxErrorInfo(
                            line=line_no,
                            column=col_no + 1,
                            message=(
                                f"Static analysis resource limit reached: "
                                f"bracket nesting depth exceeded limit ({max_nesting} levels)."
                            ),
                            snippet=snippet,
                        )
                elif tok.string in _CLOSE_DELIMITERS:
                    if depth > 0:
                        depth -= 1
        except (tokenize.TokenError, IndentationError):
            # Incomplete strings/unmatched brackets fall through to ast.parse()
            # so callers receive the standard line-accurate SyntaxErrorInfo.
            return None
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

        max_nesting = getattr(settings, "MAX_BRACKET_NESTING", SafeASTParser.MAX_BRACKET_NESTING)
        nesting_error = SafeASTParser._check_nesting_depth(code, max_nesting)
        if nesting_error is not None:
            return None, nesting_error

        # Tier 2: Parser-stage execution with recoverable exception handling
        try:
            tree = ast.parse(code)
            
            # Tier 3: Post-parse AST validation using strictly bounded iterative traversal
            # (Prevents recursive call stack exhaustion when inspecting deep trees)
            node_count = 0
            stack = [(tree, 1)]
            
            while stack:
                curr_node, curr_depth = stack.pop()
                node_count += 1
                
                if node_count > SafeASTParser.MAX_AST_NODES:
                    raise ValueError(f"AST node count exceeded limit ({SafeASTParser.MAX_AST_NODES} nodes).")
                if curr_depth > SafeASTParser.MAX_AST_DEPTH:
                    raise RecursionError(f"AST nesting depth exceeded limit ({SafeASTParser.MAX_AST_DEPTH} levels).")
                
                # Push children to iterative stack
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
            # Extract line snippet safely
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
