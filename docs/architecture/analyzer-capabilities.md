# Analyzer Capabilities and Supported Python Patterns

**Historical implementation snapshot:** `main`, commit `b60f2328a74702fdfa0ed73e0682b3e81cb8c95a`.

---

## 1. Overview and Core Philosophy

The Python Code Intelligence & Performance Workbench provides deterministic, zero-execution static analysis of Python source code. The analyzer models time and space complexity, recurrence relations, call graph relationships, control flow graphs (CFGs), cyclomatic complexity, Halstead software metrics, and AST structural properties without executing the submitted code.

### 1.1 The Zero-Execution Boundary

The analyzer enforces an absolute zero-execution boundary:
- No dynamic execution primitives (`eval`, `exec`, `compile` for execution) are ever invoked on submitted code.
- No subprocesses are spawned to execute or trace submitted code.
- No dynamic profiling, CPU timing, hardware performance counters, or heap tracing are performed.
- Analysis output represents theoretical asymptotic bounds ($O$, $\Theta$) derived purely from syntax inspection and mathematical pattern matching.

Theoretical estimates must not be confused with hardware-dependent runtime benchmarks. Wall-clock runtimes depend on interpreter overhead, JIT compilation, caching, memory hierarchy, and operating system scheduling; static analysis derives asymptotic growth rates with respect to symbolic input sizes.

### Selected standard-library sequence operations

The analyzer recognizes the following documented families after a visible,
unconditional absolute import proves the origin. Direct and qualified imports,
including `as` aliases, are supported. Shadowed or rebound names, unproven
sequence types, opaque imports and unsupported APIs remain unresolved.

| Standard-library call | Time | Effect |
| --- | --- | --- |
| [`heapq`](https://docs.python.org/3/library/heapq.html) `heappush`, `heappop`, `heapreplace`, `heappushpop` | O(log n) | Updates a built-in list in place (push may grow it, pop shrinks it). |
| `heapq.heapify` | O(n) | Reorders a list in place, unlike repeated heap pushes. |
| [`bisect`](https://docs.python.org/3/library/bisect.html) `bisect`, `bisect_left`, `bisect_right` | O(log n) | Searches a list or tuple without mutation; a fixed literal upper bound can make the search constant. |
| `bisect.insort`, `insort_left`, `insort_right` | O(n) | Searches and then shifts list items to insert one; bounding the search does not bound the shifting. |

For bisect and insort, a prior module-level function that simply returns its argument or a literal is treated as a constant-cost key. Search applies the key to each probed item. Insertion also applies it once to the item being inserted. Dynamic callbacks and custom sequences remain unresolved.

Here `n` is the input sequence length at the operation (its maximum over
calls when used in a loop), not the number of items in the search key. When
the sequence size is independent of the surrounding loop bounds, it is shown
as `m` in the composed expression. A growing call directly inside iteration
over the same list leaves the loop cardinality unresolved.

These are upper bounds under unit-cost comparison/indexing and amortized list
resizing; the operations require O(1) auxiliary work space, excluding input
storage, capacity changes and eager argument evaluation. Repeated insertions
into a named list in a bounded loop can retain one extra slot per call; the
function's memory bound includes those slots. An accepted built-in
type annotation is an assumption about the actual argument, not runtime type
checking. Custom sequences and key callbacks, dynamic search bounds or starred
argument unpacking are not modeled. Source and imports are never executed.

---

## 2. AST Parsing Boundary and Safety Limits

The AST parsing stage is implemented by `SafeASTParser` in `backend/app/analyzers/ast_parser.py`. It converts submitted raw Python source text into a Python standard library `ast.AST` tree while enforcing strict multi-tiered resource boundaries.

```
+-------------------------------------------------------------------------------+
| Raw Source Code String                                                        |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| Tier 1: Pre-Parse Validation                                                  |
| - Byte size check: len(code.encode("utf-8")) <= MAX_CODE_LENGTH_BYTES (100KB) |
| - Line count check: len(code.splitlines()) <= MAX_CODE_LINES (3,000 lines)    |
| - Delimiter nesting check: bracket depth <= MAX_BRACKET_NESTING (128 levels)  |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| Tier 2: Parser Invocation                                                     |
| - ast.parse(code, feature_version=...)                                      |
| - Validates optional target_python_version (min 3.4 on <=3.12, 3.7 on 3.13+)  |
| - Recovers from SyntaxError, ValueError, MemoryError, TypeError               |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| Tier 3: Post-Parse Iterative AST Traversal Validation                         |
| - Bounded explicit stack traversal (ast.iter_child_nodes)                     |
| - Node count check: total_nodes <= MAX_AST_NODES (10,000 nodes)               |
| - Tree depth check: current_depth <= MAX_AST_DEPTH (200 levels)               |
+-------------------------------------------------------------------------------+
                                       |
                                       v
                         Safe AST Tree (ast.Module)
```

### 2.1 Enforced Resource Boundaries

| Resource Limit | Default Value | Configuration Source | Enforcement Point | Failure Result |
|---|---|---|---|---|
| **Source Byte Size** | `100,000` bytes (~100 KB) | `settings.MAX_CODE_LENGTH_BYTES` (`backend/app/core/config.py`) | Before `ast.parse()` | `SyntaxErrorInfo` (line 1, col 1) |
| **Source Line Count** | `3,000` lines | `settings.MAX_CODE_LINES` (`backend/app/core/config.py`) | Before `ast.parse()` | `SyntaxErrorInfo` (line 1, col 1) |
| **Bracket Nesting Depth** | `128` levels | `settings.MAX_BRACKET_NESTING` (`backend/app/core/config.py`) | Before `ast.parse()` (Tokenizer scan) | `SyntaxErrorInfo` (offending token line, col) |
| **AST Node Count** | `10,000` nodes | `SafeASTParser.MAX_AST_NODES` (`backend/app/analyzers/ast_parser.py`) | After `ast.parse()` (Iterative check) | `SyntaxErrorInfo` (line 1, col 1) |
| **AST Nesting Depth** | `200` levels | `SafeASTParser.MAX_AST_DEPTH` (`backend/app/analyzers/ast_parser.py`) | After `ast.parse()` (Iterative check) | `SyntaxErrorInfo` (line 1, col 1) |

### 2.2 Critical Implementation Details

1. **Configurability Distinction**: Pre-parse limits (`MAX_CODE_LENGTH_BYTES`, `MAX_CODE_LINES`, and `MAX_BRACKET_NESTING`) are configuration-backed via Pydantic `BaseSettings` in `backend/app/core/config.py` and can be overridden via environment variables or a `.env` file. In contrast, post-parse AST node and depth limits (`MAX_AST_NODES` and `MAX_AST_DEPTH`) are defined as hardcoded class attributes on `SafeASTParser`.
2. **Iterative Stack Traversal**: Post-parse validation iterates child nodes using an explicit Python list stack (`stack = [(tree, 1)]`). This design strictly avoids recursive function calls in Python, preventing Python call-stack exhaustion when inspecting deep syntax trees.
3. **Parser Protection Boundary**: Before `ast.parse()` runs, `SafeASTParser._check_nesting_depth()` performs a tokenizer-aware bracket depth scan (`tokenize.generate_tokens`) so delimiters inside comments and string literals are ignored while pathological bracket nesting is rejected before CPython's C-extension parser constructs an AST. Post-parse validation (`MAX_AST_NODES`, `MAX_AST_DEPTH`) then bounds all downstream analyzers.

### 2.3 Target Python Syntax Version Selection vs. Semantic Modeling

- **Explicit Syntax Target (`target_python_version`)**: Callers may supply `target_python_version` (in `'major.minor'` format, e.g. `'3.10'`, `'3.11'`) on `AnalyzeRequest` or pass it to `SafeASTParser.parse_code()`, or deployments may configure `settings.DEFAULT_TARGET_PYTHON_VERSION`. When omitted, the parser defaults to the active backend interpreter's grammar (`feature_version=None`), preserving backward compatibility.
- **Validation & Bounds**: Target versions are validated by `validate_target_python_version()` in `backend/app/core/python_version.py` (minimum `3.4` on Python <= 3.12, `3.7` on Python 3.13+, up to the active runtime version). Malformed strings, below-minimum targets, or versions newer than the running backend interpreter return a structured validation error (HTTP `422` on `POST /api/analyze`, or `SyntaxErrorInfo` on direct `SafeASTParser.parse_code()` calls).
- **Syntax Compatibility vs. Semantic Modeling**: `target_python_version` controls **AST grammar acceptance only** via CPython's `ast.parse(..., feature_version=...)` mechanism. It does **not** imply that all runtime or standard-library semantics for that Python release are modeled differently; cost-model, CFG, and call-graph semantics remain governed by the workbench's unified static analyzer model.

---

## 3. Function Indexing and Scope Inventory

Callable discovery and syntactic scoping are managed by `FunctionIndex` and `FunctionInfo` in `backend/app/analyzers/function_index.py`.

### 3.1 Function Identification and Qualified Names

Every callable encountered in the AST is assigned a deterministic identifier (`func_id`) and classified by syntactic type:

```
func_id format: "{qualified_name}@{lineno}"
```

For example, a method `bar` in class `Foo` defined at line 12 is assigned:
- `name`: `"bar"`
- `qualified_name`: `"Foo.bar"`
- `func_id`: `"Foo.bar@12"`

### 3.2 Module Pseudo-Function

The module root is indexed as a special pseudo-function with `func_id = "<module>"`, `name = "<module>"`, and `qualified_name = "<module>"`.

The indexer evaluates `has_executable_module_code` by scanning top-level statements for meaningful execution:
- **Non-executable statements**: Docstrings, string constants, and pure import statements (`ast.Import`, `ast.ImportFrom`) are excluded.
- **Executable statements**: Top-level loops (`For`, `While`), function invocations (`ast.Call`), assignments with function calls or comprehensions, `Try`, `With`, and `If` blocks (such as `if __name__ == '__main__':`) set `has_executable_module_code = True`.
- **Definition-time expressions**: Function decorator expressions and default argument expressions execute at module load time; if they contain function calls, they are tracked as module execution statements.
- **Trusted decorators**: a decorator is trusted only when `FunctionIndex.resolve_origin()` proves where it comes from. That means an import from the standard library (`from functools import lru_cache`, `import dataclasses` + `@dataclasses.dataclass`, aliases included), or an unbound built-in (`staticmethod`, `classmethod`, `property`). A name that the analysed source defines, assigns, imports from elsewhere or never imports is not trusted, even if it matches a known name. An origin is also untrusted when the source rebinds it, or an enclosing module attribute, through attribute assignment or deletion (`dataclasses.dataclass = custom`, `del abc.ABCMeta`, also via an alias or inside a function) or through `setattr`/`delattr`. A `setattr` with a non-constant name untrusts the whole module. See `FunctionIndex.reassigned_origins`. For a trusted decorator only its arguments are analysed; any other decorator expression is analysed as written. Trusted function decorators: `staticmethod`, `classmethod`, `property`, `functools.cache`, `functools.lru_cache`. Trusted class decorators: `dataclasses.dataclass`, `functools.total_ordering`, `enum.unique`, `typing.final`, `typing.runtime_checkable`. Known metaclasses: `type`, `abc.ABCMeta`.
- **Class statements**: A top-level `class` statement is kept in `module_statements`, because its decorators, bases, keywords and body run when the module executes it. It sets `has_executable_module_code = True` only when defining the class does work beyond binding names: a call, loop or comprehension in that class-definition code, or one of the class-creation hooks listed in §7. Method bodies are deferred and never count. Applying a trusted decorator (see below) does not count either, but calls in its arguments do, e.g. `build_schema()` in `@dataclass(schema=build_schema())`. A class that only defines methods and constant attributes therefore leaves the analysis scope unchanged (`FunctionIndex.class_definition_has_work()`).

### 3.3 Function Classifications

| Syntactic Form | Assigned `func_type` | Detection Criteria |
|---|---|---|
| Top-level or nested function | `"function"` | `ast.FunctionDef`, no `yield`/`yield from`, not in class |
| Generator function | `"generator"` | `ast.FunctionDef` containing `ast.Yield` or `ast.YieldFrom` |
| Async function | `"async_function"` | `ast.AsyncFunctionDef`, no `yield`/`yield from` |
| Async generator | `"async_generator"` | `ast.AsyncFunctionDef` containing `ast.Yield` or `ast.YieldFrom` |
| Standard class method | `"method"` | In `ast.ClassDef`, not static/class method or generator |
| Static method | `"static_method"` | In `ast.ClassDef`, has `@staticmethod` decorator |
| Class method | `"class_method"` | In `ast.ClassDef`, has `@classmethod` decorator |
| Property getter | `"property"` | In `ast.ClassDef`, has `@property` decorator |

### 3.4 Local Variable and Name Shadowing Detection

`FunctionIndex._detect_locals_and_shadowing()` extracts parameters and assignment targets (`ast.Assign`, `ast.AnnAssign`, `ast.AugAssign`, `ast.For`) within each function scope.

If a local variable shares its name with an indexed function, the name is recorded in `func_info.shadowed_names`. During call resolution, if a call target matches a shadowed name, resolution safely rejects it as `shadowed_name:{callee_name}` rather than binding it to the outer function.

> [!NOTE]
> `FunctionIndex` provides lexical and syntactic scope discovery. It is not a complete Python runtime name-resolution engine and does not resolve dynamic globals manipulation (`globals()`), `exec`, or dynamic module patching.

---

## 4. Call Graph Analysis and Interprocedural Resolution

`CallGraph` in `backend/app/analyzers/call_graph.py` models static call edges between callers and callees across the entire syntax tree.

### 4.1 Call Target Resolution Rules

`FunctionIndex.resolve_call(caller_id, call_node)` applies deterministic resolution rules:

1. **Direct Name Call (`ast.Name`)**:
   - **Shadowed Name**: If `call_node.func.id` is in `caller.shadowed_names`, returns `unresolved_reason = "shadowed_name:{name}"`.
   - **Direct Self-Recursion**: If `caller.name == callee_name` and `caller_id != "<module>"`, resolves directly to `caller`.
   - **Nested Functions**: If a function is defined directly inside `caller_id` with matching name, resolves to that child function.
   - **Module-Level Candidates**: If candidates exist at the module level:
     - Exactly 1 candidate: resolves unambiguously to that candidate.
     - Multiple candidates: disambiguates if exactly one candidate shares the same `parent_scope_id` (sibling). Otherwise returns `unresolved_reason = "ambiguous_candidates:{name}"`.
   - **Recognized Built-in**: If name is in `BUILTIN_OPERATIONS`, returns `unresolved_reason = "builtin:{name}"`.
   - **External Function**: If unindexed and non-builtin, returns `unresolved_reason = "unresolved_external:{name}"`.
2. **Method Calls (`ast.Attribute`)**:
   - **`self.method(...)` or `cls.method(...)`**: If caller is within a class scope (`parent_scope_id` starts with `"class:"`), resolves to matching method in the same class. If not found in the immediate class scope, returns `unresolved_reason = "unresolved_method:{attr_name}"`.
   - **Canonical `super().method(...)`**: Resolved statically only for zero-argument `super().method(...)`, and the equivalent `super(CurrentClass, receiver).method(...)`, inside non-static class methods. In the explicit form, `CurrentClass` must denote the lexically enclosing class and `receiver` must be the method's first parameter, never rebound. Resolution applies when `super` is not shadowed or rebound and the single-inheritance ancestor chain to the defining method is statically established from the submitted AST (single-level or multi-level inheritance, without executing class bodies or importing modules). Calls remain explicitly unresolved (`unresolved_reason = "dynamic_dispatch:{attr_name}"`, and are not coerced into built-in container method models) when:
     - multiple inheritance is present anywhere in the class hierarchy (or on a subclass that can redirect cooperative `super()` dispatch);
     - any base in the chain is external/built-in/imported, dynamic, conditional, forward-referenced at the same lexical scope, or rebound/deleted (including tuple/list unpacking);
     - any class or resolved ancestor declares an unknown/custom metaclass (other than `type` / `abc.ABCMeta`) or `**kwargs` class keywords;
     - the target method is missing, defined conditionally, rebound in the class body, or is a `@property`;
     - `super` is shadowed or a non-canonical form (e.g. `super(Cls, self).method(...)`) is used.
   - **Post-definition class patches**: `Base.work = replacement`, `del Base.work`, the same through a plain alias (`A = Base`), and `setattr`/`delattr`/`type.__setattr__` on a source class or its alias leave calls to that method unresolved. A computed attribute name makes every method of that class unresolved. The replacement itself is never followed.
     - Statement order is used only where it is proven: a call that runs as part of a module statement (not inside a function, lambda or generator expression) before the statement that holds the first patch still resolves. Every other call is unresolved, because it can run after the patch. In module statements, a `Class.method()` call on a static or class method resolves this way; calls in class bodies and comprehensions do not.
     - *Limitation*: Writes through parameters, `cls`, containers, `globals()`, `__dict__`, or from other modules are not tracked.
   - **Arbitrary Object Method (`obj.method(...)`)**: Marked as dynamic dispatch, returning `unresolved_reason = "dynamic_dispatch:{attr_name}"`. A literal `getattr` form can resolve (§4.1.2).
3. **Complex Call Expressions**:
   - Calls on expressions (e.g. `(get_func())(arg)`) return `unresolved_reason = "dynamic_call_expression"`.

### 4.1.1 Property Accessors (receiver-aware)

A non-call attribute access runs a property accessor only when `obj` is an instance of a class whose lookup order reaches a built-in `@property` of that name: `obj.value` runs the getter, `obj.value = x` the setter and `del obj.value` the deleter. `PropertyResolver` (`backend/app/analyzers/property_resolution.py`) resolves the receiver first and then looks the member up through that receiver's class hierarchy; the attribute name alone never selects an accessor, and nothing is executed or imported. A resolved accessor is composed like any other call, so its cost is multiplied by the enclosing loops, and the cost evidence says when a setter or deleter was resolved.

- **Receiver evidence** (flow-insensitive per scope: *every* binding of the name must agree on one class): the first parameter of an instance method (`self`), a parameter or local annotated with a class name (plain or quoted), a constructor call `Cls(...)` of a class with no `__new__`, metaclass or unknown class decorator, and aliases of those. Any other binding of the name (destructuring, `for`/`with`/`except` targets, imports, augmented assignment, walrus, `del`, `match` captures, nested `def`/`class`, differing classes) removes the evidence. Names bound by an enclosing comprehension, immediately invoked lambda or class body, free variables of nested functions, and module names redeclared `global` elsewhere carry no evidence.
- **Hierarchy**: the member is found along the receiver class's C3 order when every base is a unique, unconditional source class (or `object`). A base that is imported, computed, shadowed or redefined makes the hierarchy incomplete: a member found on a class *before* the unknown part still resolves, otherwise the access is unresolved. A subclass binding of the member makes a *declared* receiver (annotation or `self`) ambiguous, including through a sibling base listed ahead in multiple inheritance; constructor receivers are exact and ignore subclasses. A `typing.Protocol` annotation never proves an accessor or a container member: protocols are not part of the receiver evidence described in §7.4.
- **Member**: an accessor resolves only when the class body binds the name with exactly one built-in `@property` getter (proven with `resolve_origin`, so a user-defined or aliased `property` does not count) and, for writes and deletions, at most one `@name.setter`/`@name.deleter` of that kind. Plain methods, literal class attributes and a property without that accessor run nothing. `@name.getter`, repeated or conditional definitions, other decorators and non-literal assignments in the body leave the access unresolved. So does an override of the method that intercepts it: `__getattribute__` for reads, `__setattr__` (or a `frozen` dataclass) for writes, `__delattr__` (or a `frozen` dataclass) for deletions.
- **Access kinds**: assignment targets include annotated assignments with a value, unpacking, `for` and comprehension targets and `with ... as` targets. A bare annotation (`obj.value: int`) assigns nothing. `obj.value += x` runs the getter, then `x`, then the setter. `Class.value` and `cls.value` in a `classmethod` act on the property object and run nothing. Zero-argument `super().value` resolves a read to the next class in a single-inheritance chain; assigning or deleting through `super()` raises, so it runs nothing.
- **Unresolved accesses**: if the source defines an accessor of the needed kind with that name but the receiver or member cannot be established, one unresolved site is recorded (`unresolved_reason = "unresolved_property:{name}:{code}"`, codes such as `unproven_receiver`, `ambiguous_receiver`, `possible_override`, `incomplete_hierarchy`, `custom_descriptor`, `custom_setattr`, `class_patched`). It is an unresolved cost: the scope becomes `PARTIAL` with `LOW` confidence and keeps its known partial work; it is never expanded into one edge per same-named accessor. A class member replaced after definition (`Cls.value = ...`, `setattr`/`delattr`/`del` on a class) unresolves every access to that name. Recursion that passes through an accessor is also unresolved, because no call expression carries arguments for a recurrence.
- **Limitations**: `setattr`/`delattr` calls on instances, `type(obj).value`, a class patched through an untracked alias, an inherited `__getattribute__`, `__setattr__` or `__delattr__` from an unknown base, and a setter or deleter defined under a different name than its property are not modelled. Calls through a property value (`obj.prop(...)`) are modelled only for the narrow statically proven forms in §4.1.3.

### 4.1.3 Callable Property Values (`obj.prop(...)`)

`PropertyResolver.resolve_callable_return()` (`backend/app/analyzers/property_resolution.py`), `CallGraph` (`backend/app/analyzers/call_graph.py`) and `CostComposer` (`backend/app/analyzers/cost_composer.py`) perform a narrow two-stage resolution for `obj.prop(...)` without executing or mutating the AST:

- **Stage 1 (Getter)**: `obj.prop` must resolve to an unambiguous, synchronous, non-generator built-in `@property` getter under the receiver and hierarchy rules of §4.1.1.
- **Stage 2 (Returned callable)**: Every execution path in the getter's own body must terminate (`return` or `raise`), every `return` must supply a value, and all `return`s must resolve to the same unambiguous target among:
  1. **Proven function reference**: a uniquely defined, unconditional, undecorated source function (module-level, enclosing function, or nested `def` inside the getter whose free-variable captures are proven), or a single unconditional local alias of one.
  2. **Proven bound method**: `self.method`, `Helper().method`, `Helper.static_or_cls_method`, or canonical `super().method` when the receiver class is established, no subclass override can intercept the method (for non-exact receivers), no `__getattribute__` or class patching applies, and no instance attribute write (`_stored_names` / `_dynamic_state`) can shadow it.
  3. **Supported lambda**: a single returned `lambda` without `yield` whose free-variable captures are all statically proven (unmodified `self` from the getter, proven source functions or classes, unshadowed built-ins, or single-bound literal constants).
- **Cost & Evaluation Order**: Both the getter edge and the returned callable (or lambda evaluation) are recorded once in evaluation order (receiver, getter, call arguments, callable) and composed into the caller, including enclosing loop multipliers.
- **Stays Unresolved**: Unproven or ambiguous receivers, subclass overrides, class/instance/global/nonlocal mutations, path-dependent or multi-target returns, dynamic factories, runtime callable objects, unprovable closure captures, and direct or mutual recursion cycles passing through callable properties remain unresolved (`PARTIAL` / `UNSUPPORTED`) rather than guessing or inferring an unsupported recurrence.

### 4.1.2 Dynamic Attribute Lookups (`__getattr__`, descriptors, literal `getattr`)

The same `PropertyResolver` uses the receiver and hierarchy evidence of §4.1.1. Source paths: `backend/app/analyzers/property_resolution.py` and `call_graph.py`; tests: `backend/tests/test_dynamic_attribute_resolution.py`. Verified against `main` commit `9924215` plus the change for issue #288.

- **`__getattr__`**: a read, or the lookup in `obj.name(...)`, adds an edge to `__getattr__` when no class in the complete hierarchy binds the name, `__init__` does not assign it, and no write could create it as an instance attribute. The call of the returned value stays unresolved. Receivers that cannot reach a `__getattr__` record nothing.
- **Custom descriptors**: a class-body assignment `name = SourceClass(...)`, `name = Alias(...)`, or `name = shared` (following a unique, unconditional, single-target local alias chain to a statically constructed `SourceClass` with no `__new__`, custom metaclass, or unknown class decorator), where `SourceClass` has `__get__`, runs that `__get__` on instance and class reads. A non-data descriptor stays unresolved (`instance_attribute`) if an instance attribute could shadow it. A data descriptor (`__set__` or `__delete__`) stays unresolved (`class_patched`) if something other than `self` writes the name.
- **`getattr(obj, "literal")`**: when the lookup is proven, `getattr` costs O(1) and adds an edge to the getter, `__get__` or `__getattr__` it runs. `getattr(obj, "name")(...)` resolves to the method only when the name is one direct definition and is never written as an attribute.
- **Stays unresolved**: non-literal names, a shadowed `getattr`, unproven or ambiguous receivers, a subclass override, decorated hooks, `__getattribute__`, and patched classes. Writing through `__dict__`, `__setattr__`, `vars(obj)` or `setattr` with a computed name anywhere in the module blocks the cases that instance attributes could shadow.
- **Limitations**: decorator-style descriptors (`@MyDescriptor def name`), rebound/conditional/reflected/imported descriptor aliases, `__set__`/`__delete__` cost, and attributes written by code outside the submitted source are not modelled.

### 4.2 Built-in and Container Operation Sets

- `BUILTIN_OPERATIONS`: `len`, `range`, `enumerate`, `zip`, `min`, `max`, `sum`, `sorted`, `reversed`, `map`, `filter`, `any`, `all`, `abs`, `round`, `int`, `float`, `str`, `bool`, `list`, `dict`, `set`, `tuple`, `print`, `next`, `iter`, `anext`, `aiter`, `hash`, `ord`, `chr`, `id`, `repr`.
- `BUILTIN_CONTAINER_METHODS`: `append`, `extend`, `pop`, `insert`, `remove`, `clear`, `index`, `count`, `sort`, `reverse`, `copy`, `get`, `keys`, `values`, `items`, `update`, `add`, `discard`.

### 4.3 Strongly Connected Components (SCCs)

`CallGraph._compute_sccs()` runs Tarjan's algorithm to partition the call graph into Strongly Connected Components (excluding `<module>`).

Tarjan's algorithm produces SCCs in reverse topological order (callees before callers / bottom-up), which dictates the bottom-up evaluation order for cost composition.
- **Single-vertex SCC with self-loop**: Direct recursion.
- **Multi-vertex SCC**: Mutual recursion cycle across 2 or more functions (e.g. `is_even` and `is_odd`).

---

## 5. Loop Complexity Analysis

`LoopAnalyzer` in `backend/app/analyzers/loop_analyzer.py` classifies individual `for`, `async for` and `while` loop structures into asymptotic complexity classes.

```
Loop Structure
  ├── ast.For
  │     ├── range(c)                     --> O(1) [Constant]
  │     ├── range(n), enumerate(col)     --> O(n) [Linear]
  │     ├── range(i) [Triangular]        --> O(n) inner, O(n²) combined
  │     ├── range(i * i) [Quadratic]     --> O(n²) inner, O(n³) combined
  │     └── range(n + m)                 --> O(n+m) [Multi-variable]
  │
  └── ast.While
        ├── Halving: n //= 2, n >>= 1     --> O(log n) [Logarithmic]
        ├── Doubling: n *= 2, n <<= 1     --> O(log n) [Logarithmic]
        ├── Binary Search (mid + bounds) --> O(log n) [Logarithmic]
        ├── Proven local helper update   --> O(log n) or O(n); Unknown when not proven
        └── Default linear condition      --> O(n) [Linear]
```

### 5.1 Supported Loop Patterns

| Loop Type | Recognized Pattern | Inferred Complexity | Relevant Regression Test |
|---|---|---|---|
| Constant `for` | `for _ in range(10):` | $O(1)$ | `test_recurrence_regression.py::test_constant_loop` |
| Linear `for` | `for x in arr:` / `for i in range(n):` | $O(n)$ | `test_complexity_analyzer.py::test_single_loop_linear` |
| Dependent Triangular | `for i in range(n): for j in range(i):` | $O(n^2)$ | `test_recurrence_regression.py::test_dependent_triangular_loop` |
| Dependent Quadratic | `for i in range(n): for j in range(i * i):` | $O(n^3)$ | `test_recurrence_regression.py::test_dependent_quadratic_loop` |
| Multi-variable Sum | `for i in range(n + m):` | $O(n+m)$ | `test_recurrence_regression.py::test_multivariate_sum_loop` |
| Nested Loops | Sequential independent loops vs nested loops | $O(n \times m)$ or $O(n^k)$ | `test_complexity_analyzer.py::test_nested_loops_quadratic` |
| Halving `while` | `while n > 1: n //= 2` (or `/=`, `>>=`) | $O(\log n)$ | `test_complexity_analyzer.py::test_halving_while_loop_logarithmic` |
| Doubling `while` | `while i < n: i *= 2` (or `<<=`) | $O(\log n)$ | `test_recurrence_regression.py::test_doubling_while_loop_logarithmic` |
| Binary Search | `while low <= high: mid = (low+high)//2; low = mid + 1` | $O(\log n)$ | `test_complexity_analyzer.py::test_binary_search` |
| Update only in a nested scope | `while n > 1: def later(): nonlocal n; n //= 2` (or a class body) | $O(n)$ fallback; a halving/doubling bound needs an update in the loop's own scope | `test_while_bound_deferred_scopes.py` |
| Update in a called local helper | `while n > 1: shrink()` where `shrink` runs `nonlocal n; n //= 2` | $O(\log n)$ or $O(n)$ when proven, otherwise `Unknown` (§5.1.1) | `test_loop_helper_progress.py` |

Halving, doubling and binary-search detection only count updates that run in the loop's own scope. The scan uses `iter_scope_nodes()`, which skips the bodies of nested functions, lambdas and classes:
- **Nested function bodies** are deferred until called.
- **Class-body assignments** bind class attributes, not the loop variable.

#### 5.1.1 Progress through local helper calls

When a loop calls a local helper that changes a condition variable through `nonlocal`/`global`, `HelperProgressResolver` in `backend/app/analyzers/helper_progress.py` tries to prove the bound. All of these must hold:

- **Condition**: a comparison (`<`, `<=`, `>`, `>=`) between a plain variable and a number or an unchanged variable. It may be one part of an `and`.
- **Same binding**: the helper's name reaches exactly one plain, undecorated `def`, and the variable it writes is the one the loop reads.
- **Simple helper**: straight-line statements only, with no calls and no branches. Supported updates are `-=`, `+=`, `//=`, `/=`, `>>=`, `*=`, `<<=` with an integer literal, and the matching `n = n - 1` forms.
- **Right direction**: every update that can run during the loop moves the variable towards the limit, and at least one runs on every iteration.
- **Right side of zero**: division must end the loop at 0 (`n > 1`, not `n >= 0`), and multiplication needs a positive literal start.
- **No hidden writers**: other calls in the loop are accepted only when the variable belongs to the function that runs the loop and every function that can write it passes the same checks. For a `global` variable the loop may call only such helpers.

A division or multiplication on every iteration gives $O(\log n)$, otherwise a fixed step gives $O(n)$. The loop entry then has a `helper_updates` list (`helper`, `helper_line`, `update`, `update_line`, `every_iteration`), and the cost evidence names the helper and its update.

If the proof fails, the loop's bound is `Unknown`, the scope is `PARTIAL`, and the reasoning gives the first condition that failed. The same applies when the loop never writes its counter itself and only calls helpers that update some other `nonlocal`/`global` name. Values returned by a helper (`n = half(n)`), helpers that call other helpers, and attribute counters (`self.n`) are not modelled. The proof assumes that the counter behaves like an ordinary number and that no other thread writes to it.

### 5.2 Break Statement Handling

`LoopAnalyzer` inspects loop bodies for `ast.Break` statements and sets `has_break = True`. A `break` inside a nested function, lambda or class body belongs to that scope and is ignored. However, because static analysis evaluates worst-case asymptotic bounds, the presence of a `break` does not alter the worst-case asymptotic classification.

### 5.3 Finite async iteration

For a direct call to a unique, visible, undecorated local async generator, the analyzer checks the entire body. It accepts a sequence of unconditional literal or bare yields, one simple loop with one yield per item, or a straight-line sequence of such segments (literal yields and simple synchronous loops in any order), whose counts are summed. A filtered segment makes the total an upper bound, and any other statement in the sequence (branches, assignments, `while`, `return`, `async for`, awaited yields) leaves the source unresolved. The loop can iterate over a list or tuple of scalar literals or an unshadowed built-in `range` with fixed integer arguments and a nonzero step. A single positional literal argument can supply the sequence or the stop in `range(stop)`. One additional local generator may forward a proven source using `async for` and literal arguments.

```python
async def source(stop):
    for x in range(stop):
        yield x

async def consume():
    async for item in source(3):
        pass
```

Here the consumer has a fixed count of three. In `POST /api/analyze`, each `async_for` entry in `loops` or its nested `children` includes `bound_provenance` and `bound_limitations` alongside the following fields.

| `bound_status` | `iteration_bound` | Interpretation |
|---|---|---|
| `exact` | Integer, including zero | Items available on normal exhaustion of a fresh source. |
| `bounded` | Integer upper bound | An item truth filter (`if x: yield x`) or a possible consumer exit (`break`, `return`, `raise`) can reduce the count. |
| `unresolved` | `null` | No finite proof. The iteration cost stays `Unknown` and the consumer stays `PARTIAL`. |

Counts apply per entry into a loop, assuming normal execution and stable bindings. They do not predict latency, cancellation, exceptions or external monkey-patching. Fixed counts contribute an $O(1)$ multiplier. An unresolved nested stream or an unknown body operation can still make total time unknown. A dynamic argument to `range`, an arbitrary async iterable, a queue, a network stream or a custom iterator supplies no proof. Single-clause eager async list, set and dict comprehensions use the same source checks for cost composition. Their output size can be smaller than the iteration count.

Source and verification for #201 are in `backend/app/analyzers/{generator_delegation,call_graph,loop_analyzer,cost_composer,cost_evidence,operation_analyzer,complexity_analyzer}.py` and `backend/tests/test_async_iteration_bounds.py`, developed against base `12a67818b8365374747d08b651140c66c6e22954`.

### 5.4 Local iterator state machines

A synchronous `for` statement that directly constructs a local iterator class can receive a fixed bound. No instance is constructed or advanced.

Class: defined once at module level, with no decorators, keywords or bases other than `object`. It contains exactly `__init__`, `__iter__` and `__next__` (plus a docstring or `pass`). The class name is used only for construction.

```text
__init__ : (self.field = INT | LITERAL_SEQUENCE | parameter)*
__iter__ : return self
__next__ : if self.i OP LIMIT: raise StopIteration
           [value = self.i | self.items[self.i]]
           self.i (+= | -=) INT
           return value | self.i | SCALAR_LITERAL
```

Constructor arguments and defaults must be integer literals or list/tuple literals of scalars.

| Form | `LIMIT` | Allowed `OP` |
|---|---|---|
| Counter, positive step | `INT` or `self.field` | `>=`, `>`, `==` |
| Counter, negative step | `INT` or `self.field` | `<=`, `<`, `==` |
| Sequence, positive step, start >= 0 | `len(self.items)` | `>=`, `==` |

`==` is accepted only when the steps land exactly on the limit. The sequence form requires the `value = self.items[self.i]` statement.

The loop entry carries `bound_status` (`exact`, `bounded` when the consumer may `break`, `return` or `raise`, or `unresolved`), `iteration_bound`, `bound_provenance` and `bound_limitations`. A fixed bound is an $O(1)$ multiplier. A local class with `__iter__`, `__next__` or a base class that fails these rules is `Unknown`, as is a stored instance (`it = Counter()`).

Not covered: comprehensions and built-in consumers such as `list(it)`, imported classes, parameters that receive an iterator, nested classes and separate iterable/iterator class pairs. Source: `backend/app/analyzers/iterator_state.py`. Tests: `backend/tests/test_iterator_state_bounds.py`.

---

## 6. Recursion Analysis and Recurrence Solving

Recursive call structures are discovered by `RecursionAnalyzer` (`backend/app/analyzers/recursion_analyzer.py`) and solved symbolically by `RecurrenceSolver` (`backend/app/analyzers/recurrence_solver.py`).

### 6.1 Recurrence Extraction Pipeline

1. **Worst-Case Branching Factor**: `_calculate_worst_case_branches` walks statement control flow to compute the maximum number of recursive calls executing along any single execution path (distinguishing sequential branches in `if/else` from multiple calls in the same basic block).
2. **Argument Transformation Analysis**: Inspects argument expressions passed to recursive invocations:
   - Slicing (`arr[1:]` or `arr[:mid]`): detects linear reduction or divide-and-conquer splitting.
   - Binary operations (`n - 1`, `n // 2`): derives step sizes and reduction classes.
3. **Local Work per Frame**: Calculates local work $f(n)$ performed inside the function body (e.g. slicing costs, loops, or built-in calls like `sum` or `min`).
4. **Output Materialization**: Detects if results are accumulated into collections across calls (e.g. `result.append(list(current))`).

### 6.2 Solved Recurrence Families

| Recurrence Family | Mathematical Form | Derived Time Complexity | Derived Auxiliary Space | Verified Test Example |
|---|---|---|---|---|
| **Linear Decrement (Single Call)** | $T(n) = T(n - 1) + O(1)$ | $O(n)$ | $O(n)$ (Stack) | `test_linear_recursion` |
| **Linear Decrement (Multiple Calls)** | $T(n) = 2 T(n - 1) + O(1)$ | $O(2^n)$ | $O(n)$ (Stack) | `test_exponential_recursion` |
| **Multi-Term Decrement** | $T(n) = T(n - 1) + T(n - 2) + O(1)$ | $O(2^n)$ | $O(n)$ (Stack) | `test_multi_term_fibonacci` |
| **Divide-and-Conquer (Binary Search)** | $T(n) = T(n / 2) + O(1)$ | $O(\log n)$ | $O(\log n)$ (Stack) | `test_half_size_logarithmic` |
| **Divide-and-Conquer (Merge Sort)** | $T(n) = 2 T(n / 2) + O(n)$ | $O(n \log n)$ | $O(n)$ (Stack + Slices) | `test_merge_sort_recurrence` |
| **Divide-and-Conquer (4-way split)** | $T(n) = 4 T(n / 2) + O(n)$ | $O(n^2)$ | $O(\log n)$ (Stack) | `test_divide_conquer_4_parts_quadratic` |
| **Recursion Inside a Fixed Range** | $T(n) = k \cdot T(n - 1) + O(1)$ | $O(n)$ for one call per frame, $O(k^n)$ for $k > 1$ | $O(n)$ (Stack) | `test_recursion_inside_fixed_range` |
| **Recursion Inside an Input-Sized Range** | $T(n) = n \cdot T(n - 1) + O(n)$ | $O(n!)$ | $O(n)$ (Stack) | `test_recursion_inside_loop_factorial` |
| **Memoized Recursion** | State-space $n$, $O(1)$ transitions | $O(n)$ | $O(n)$ (Cache + Stack) | `test_memoized_fibonacci_linear` |
| **Unsupported Recurrence** | Non-standard / unmodeled equations | `Unsupported` | $O(1)$ fallback | `test_unresolved_external_call` |

### 6.3 Master Theorem Cases for Divide-and-Conquer Recurrences

`RecurrenceSolver._solve_divide_and_conquer()` uses the Master Theorem for the named families above and other supported divisors. For $T(n) = a\,T(n/c) + f(n)$ with $p = \log_c a$ and local work $f(n) = \Theta(n^d \log^k n)$:

| Case | Condition | Result |
|---|---|---|
| 1 | $p > d$ | $\Theta(n^p)$ — the leaves dominate |
| 2 | $p = d$ | $\Theta(n^d \log^{k+1} n)$ — summing across $\log_c n$ levels adds one logarithmic factor |
| 3 | $p < d$ | $\Theta(n^d \log^k n)$ — the root work dominates |

Case 2 adds one logarithmic factor at **every** degree, so $T(n) = 2T(n/2) + \Theta(n)$ is $\Theta(n \log n)$ and $T(n) = 4T(n/2) + \Theta(n^2)$ is $\Theta(n^2 \log n)$ (issue #183). A logarithmic factor already present in $f$ is incremented rather than discarded: $T(n) = 4T(n/2) + \Theta(n^2 \log n)$ is $\Theta(n^2 \log^2 n)$.

The result is carried in `ComplexityClass` as a polynomial degree together with a logarithmic degree, so the factor participates in comparison, dominance, sequential composition and multiplication rather than being a display label. $n^2 \log n$ ranks above $n^2$ and below $n^3$, and a product adds both exponents.

**Applicability.** The solver requires a positive integer branching factor and a finite divisor $c > 1$ before deriving a bound on time or stack depth. A valid divisor gives $O(\log n)$ stack depth, with logarithm base $c$ in the derivation. The merge-sort space model also includes a linear buffer for $2T(n/2)$ with linear local work. The AST extractor currently models recognized divisions as halving, so solver tests supply other divisor values directly.

The cases are stated for local work of the form $n^d \log^k n$. Work the analyzer models as exponential, factorial, a multi-variable sum or an unresolved cost has no such $(d, k)$, so the recurrence is reported unsolved with LOW confidence. Case 3's regularity condition $a\,f(n/c) \le q\,f(n)$ for some $q < 1$ holds for the stated growth rates because $a / c^{\,d} < 1$ follows from $p < d$.

**Tightness.** Case 1 has a tight bound from the leaf count even if the local work is known only as an upper bound. In Cases 2 and 3, an upper bound on local work yields an upper bound on the solution.

**Exponent comparison.** $p = d$ is decided as $a = c^{\,d}$ for integer $d$ rather than by comparing floating-point logarithms, which are not reliable at the boundary — `math.log(243, 3)` is `4.999999999999999`, not `5`. A fractional degree falls back to the computed exponent with a tolerance narrow enough not to merge genuinely different exponents such as $\log_2 3 = 1.585$ and $1.5$.

The loop recurrence solver uses a proven iteration count for a single `range` loop with straight-line recursive calls that decrement the first parameter by one. A nonempty fixed-size loop requires a terminating base case. An empty range leaves only local work. The analyzer reports a partial result for loop bounds or recursive call paths it cannot prove, including independent bounds such as `range(m)` when recursion decrements `n`.

---

## 7. Operation Cost Modeling and Performance Pitfalls

`OperationAnalyzer` (`backend/app/analyzers/operation_analyzer.py`) and `CostComposer` (`backend/app/analyzers/cost_composer.py`) model standard library operation costs and flag algorithmic performance anti-patterns.

**Per-scope analysis (execution-time semantics).** Each function's operations, allocations, loop flags and comprehensions are collected only from code that runs when that function's body runs. The module's are collected only from code that runs at module level. The operation scans use `iter_execution_nodes()` from `function_index.py`, and the call-graph visitor applies the same rules:

| Construct | Charged to the enclosing scope? |
|---|---|
| Nested `def` / `async def` **body** | No. It runs only when called and is analysed as its own scope. Callers are charged through a resolved call edge, e.g. `Sequential call to 'helper' (O(n log n))`. |
| Decorators and default values of a nested `def` | Yes. They run when the `def` statement executes. |
| Parameter and return **annotations** of a `def` (nested or top-level) | Yes, when annotations are evaluated eagerly: Python 3.11–3.13 without `from __future__ import annotations`. No under PEP 563 (`from __future__ import annotations`) or Python 3.14+ (PEP 649). See `annotations_evaluated_eagerly()`. |
| Variable annotations (`x: T = v`) | At module and class scope, only when annotations are eager. Local variable annotations never run. |
| Nested `class` **body** | Yes. It runs when the `class` statement executes, together with its decorators, bases and keywords. |
| Method bodies inside a class | No (deferred like any `def`). |
| Lambda default values | Yes. They run when the lambda is created. |
| Lambda **body** | Only when the lambda is invoked in a recognised way: called immediately (`(lambda: ...)()`), or passed as `key=` to `sorted`/`min`/`max`/`.sort()`. Otherwise it is deferred. |
| `key=` callback **repetition** | A `key=` lambda runs once per element of the input. With an O(1) body, the total is O(n), which the call already dominates, so the result stays `COMPLETE`. With any other work, the per-element cost has no established size relationship. In that case the known cost is kept as a lower bound, a `callback_repetition` unresolved cost explains why, and the analysis is marked `PARTIAL`. A complete `O(n log n)` result is never reported in that case. |

For top-level functions, `FunctionIndex` adds eager annotation expressions that contain calls to `module_statements`, as it already does for decorators and default values. Their calls are therefore composed into the module scope, for example `def endpoint(data: prepare())` composes `Sequential call to 'prepare'`.

Class statements are module (or enclosing-function) execution in the same way: `module_statements` keeps them, `ScopeCallVisitor.visit_ClassDef()` records the calls in their decorators, bases, keywords and body as call sites of the scope that runs the `class` statement, and `LoopAnalyzer.analyze(..., skip_nested_functions=True)` reports loops in class bodies (but not in methods) at the depth of the `class` statement. For example, `class Registry: values = build_values(100)` composes `build_values` into the module cost.

Class creation can also run code the analyzer does not model. `FunctionIndex.class_definition_effects()` reports three cases, and `CostComposer` adds an unresolved cost with `context: "dynamic_class_definition"` to the scope that runs the class statement, which marks it `PARTIAL`:

- a class decorator that is not a trusted standard-library one (§3.2), because the decorator is called with the new class. A decorator that merely has a trusted name (e.g. a user-defined `dataclass`) is reported as unverified. Calls in the decorator expression itself are still resolved normally;
- a `metaclass=` other than `type` or `abc.ABCMeta`, also checked by origin;
- an `__init_subclass__` defined in the analysed source on a directly named base class. These hooks are indexed once per file in `FunctionIndex.init_subclass_hooks`.

A deferred lambda whose body does cost-relevant work (an operation, an allocation, a comprehension, a call that is not a known O(1) built-in, or a `len()` whose receiver is not established as described in §7.1) is reported conservatively, not assumed. It appears in the function's `unresolved_costs` with `context: "deferred_callback"` and a reason naming the line and the work, and it marks the analysis `PARTIAL`. Calls inside a deferred lambda body are not call-graph edges of the enclosing scope.

The file-wide optimization suggestions come from `OperationAnalyzer.analyze_all_scopes()`. It analyses every scope separately and merges the results, so each scope's hints are reported exactly once.

### 7.1 Built-in Function and Container Method Cost Models

```python
BUILTIN_COST_MODEL = {
    "len": O(1), "range": O(1), "print": O(1), "abs": O(1), "round": O(1),
    "int": O(1), "float": O(1), "bool": O(1), "enumerate": O(1), "zip": O(1),
    "reversed": O(1), "next": O(1), "iter": O(1), "anext": O(1), "aiter": O(1),
    "hash": O(1), "ord": O(1), "chr": O(1), "id": O(1), "repr": O(1),
    "min": O(n), "max": O(n), "sum": O(n), "all": O(n), "any": O(n),
    "list": O(n), "dict": O(n), "set": O(n), "tuple": O(n),
    "sorted": O(n log n)
}

BUILTIN_METHOD_COST_MODEL = {
    "append": O(1), "pop": O(1), "clear": O(1), "add": O(1), "discard": O(1),
    "get": O(1), "keys": O(1), "values": O(1), "items": O(1),
    "extend": O(n), "insert": O(n), "remove": O(n), "count": O(n),
    "index": O(n), "copy": O(n), "update": O(n)
}
```

`len()` is the one entry not read from this table. `len(obj)` dispatches through `type(obj).__len__`, which a user-defined class can implement with input-proportional work, so the constant cost is applied only to a receiver the source establishes (issue #125). `CostComposer._resolve_length_call_cost()` resolves one of three outcomes:

- a receiver established as a built-in sized type (`list`, `tuple`, `dict`, `set`, `frozenset`, `str`, `bytes`, `bytearray`) — by expression form, by a parameter annotation, or because every binding the name has in its scope agrees — keeps the O(1) model;
- a receiver identified as a class this source defines contributes that class's own composed `__len__` cost, followed through `type(obj).__len__` only (a plain `def` in the class body, inherited through source-defined bases);

A class answers for a name only where that name reaches it. A bare name resolves locally, then through enclosing *function* scopes, then at module level, so a class defined inside one function is not evidence for a name read in another, and a `class` statement in a class body binds an attribute rather than a name a method can read. Three further shapes leave the dispatch target unresolved rather than guessed:

- **the allocator** — `cls(...)` returns whatever `cls.__new__` returns, so constructor evidence is accepted only when `__new__` is provably identity-preserving. Any class-body binding of the name that is not a plain method definition (an assignment, including `staticmethod(...)` and destructuring, an import, a `del`) is what instantiation actually calls, and is treated as unproven — directly or inherited from a source base class.
- **rebinding after the class statement** — `Container.__len__ = f`, `del Container.__len__` and the `setattr`/`delattr` equivalents change what `type(obj).__len__` reaches but cannot appear in the class body under that spelling. The rebound name is traced back through the module's alias graph, so a rebinding reached through any number of hops (`Alias1 = Container; Alias2 = Alias1; Alias2.__len__ = f`) stops the body's method from answering for `Container`, and so does one on a base the class inherits from. Edges come from bindings whose right-hand side is a bare name — plain assignment, annotated assignment, walrus, and element-wise tuple unpacking; `a += b` is not an alias. A name bound from several places keeps every candidate, so reassignment and conditional binding mark each class the name could hold rather than choosing one. The walk is breadth-first with a visited set, so a cycle terminates, and is capped at 64 names; exceeding the cap is reported as an unattributable rebinding rather than a truncated answer. A rebinding whose target is not a name at all — a subscript, a call result, an attribute path, or a computed attribute name — leaves every source class unresolved. `self.__len__ = f` is an instance attribute and does not affect the built-in, which consults the type.

  A target the chain cannot place — a name bound from a call result or an attribute path (`A = factory()`, `A = Holder.Ref`), or one this source never binds — may be a class, so it withholds the constant-time claim from every source class rather than being ignored. The exception is a target established as an *instance*, where the write lands in the instance's `__dict__` and cannot change `type(obj).__len__`: the bound receiver of anything a class body defines (method, async method, property, generator — identified by ownership, never by the parameter being spelled `self`), a parameter annotated with a class or built-in type, or a name bound only from constructor calls. A `classmethod`'s first parameter is the class itself and so is treated as a class, and a `staticmethod` has no bound receiver at all.

  Alias edges are keyed by scope, so a local `Helper = Container` in one function does not answer for an unrelated `Helper` in another, while a chain that genuinely reaches the class — including one read from an enclosing scope by a closure, or re-targeted by `global`/`nonlocal` — still does. What remains outside the model is any flow sensitivity: the analyzer cannot tell which of several bindings is live at the rebinding, so it keeps every candidate.
- **subclass ambiguity** — an annotation declares a type that an instance of any subclass satisfies, so a source subclass binding its own `__len__` makes the dispatch target ambiguous.
- any other receiver, a `len` the source may have rebound, and a `.len()` attribute call are reported through the usual unresolved-cost convention: the proven contribution stays in `known_time_complexity`, the total becomes `Unknown`, and the scope is `PARTIAL`.

The same resolution applies inside a deferred lambda body (§7, above). A lambda body is its own scope, so a name the lambda binds is resolved there rather than in the enclosing scope: its `*args`/`**kwargs` start out as a fresh tuple and dict, while any other parameter carries no annotation (a lambda takes none) and is unproven. A `key=` callback invoked in a recognised way needs none of this — its body runs in the enclosing scope, so its `len()` is an ordinary call site.

### 7.2 Diagnosed Performance Pitfalls

1. **Repeated Sorting in Loop**: `sorted()` or `.sort()` invoked inside a loop is flagged as a performance pitfall that degrades performance to $O(n^2 \log n)$.
2. **Quadratic Insertion**: `lst.insert(0, val)` inside a loop shifts elements on each call, producing an $O(n^2)$ bottleneck; suggests `collections.deque`.
3. **Linear Search in Loop**: `x in lst` inside a loop where `lst` is inferred as a list produces $O(n^2)$ time; suggests conversion to a `set` or `dict`.
4. **String Concatenation in Loop**: `+=` on an immutable string inside a loop produces quadratic reallocation; suggests `str.join()`.
5. **2D Matrix Allocation**: Nested list comprehensions (e.g. `[[0]*n for _ in range(n)]`) allocate $O(n^2)$ auxiliary space.
6. **Sequence Copies** (issue #342): slices, concatenation and repetition of a proven built-in `list` or `tuple` are priced by the size of each operand, with the same symbolic sizes as unpacking and set operators. `a + b` costs $O(n + m)$ time and space, `a * k` costs $O(n \cdot m)$ time and space where $m$ is the value of `k`, and `a += b` costs $O(m)$ time with no new sequence. A slice costs the size of its receiver. Constant-bounded slices (`a[:3]`), all-literal operands (`[1, 2] * 3`) and empty-literal repetition (`[] * n`) stay $O(1)$. In a loop, concatenation and repetition are multiplied by the iterations, and `res = res + b` grows on every pass; slices keep the existing slice-in-loop rule. Copies inside lambdas and comprehensions are left to the models that already handle those, and strings keep their own cost model.

**Receiver-aware string calls.** For a direct call on a statically established built-in
`str`, the composer models this subset (CPython-style upper bounds, not tight bounds):

| Operations | Time upper bound | Auxiliary/output storage upper bounds |
| --- | --- | --- |
| `find`, `rfind` | `O(s*p)` | `O(p)` temporary widening; scalar output |
| `split`, `rsplit`, `partition`, `rpartition` | `O(s*p)`; whitespace splitting `O(s)` | `O(p)` temporary widening for a supplied separator; `O(s)` output |
| `replace` | `O(s*p + s*r)` | `O(p + s*r)` temporary Unicode normalization; `O(s*r)` output |
| `join` | `O(k + t + k*s)` | `O(t + k*s)` output; `O(k)` temporary storage for iteration over a string, otherwise constant for a built-in list/tuple |

Here `s` is the receiver length, `p` the needle/separator length, `r` the replacement
length, `k` the number of joined items, and `t` their total text length. Dimensions
denote one plus length/count, so empty input is covered; a string literal or
fixed literal cardinality is constant. Replacement may copy up to `s` matches
even for an empty old substring. For example, a two-level loop with both loops
bounded by `n` multiplies *both* terms of `replace` by `n²`. If an explicit loop symbol
would be confused with a string size, the total stays partial.
See [CPython's Unicode implementation](https://github.com/python/cpython/blob/3.13/Objects/unicodeobject.c)
for width conversions and allocation details.

**Membership outside loops (issue #345).** A single `x in seq` or `x not in seq` at function scope costs $O(n)$ time when `seq` is proven to be a built-in `list` or `tuple` (literal, constructor, agreeing assignment or annotation). Sets and dicts stay $O(1)$. A literal of constants such as `x in (1, 2, 3)` stays $O(1)$. Inside a loop the existing linear-search-in-loop rule still applies, and membership inside a lambda or comprehension is left to the rules that already handle those.

Literals and agreeing local bindings supply receiver evidence. An unshadowed
built-in annotation is a conditional contract, not a runtime guarantee; a
source class with an unproven or non-`object` base prevents using such an
assumption. Unknown, shadowed, inconsistently rebound, or custom receivers
are not classified by spelling. More complex index/count expressions,
user-defined string conversions, unproven iterables, and arbitrary unpacking remain unresolved. Literal
list/tuple inputs to `join` must have established string items; for proven
built-in list/tuple inputs the bound is conditional on a successful string
join. The model does not infer the size accumulated by arbitrarily retaining
results across calls or loops, and does not add new slicing or recurrence rules.
Directly returned results are recorded as output, while other call results
contribute to the existing peak live-heap estimate.

---

**Space of built-in copies (issue #341).** At function scope, `list(x)`, `tuple(x)`, `set(x)`, `frozenset(x)`, `dict(x)`, `sorted(x)` and `.copy()` on a proven built-in list, dict or set record an $O(n)$ "Container Copy" allocation, unless the input is provably constant-sized (`list((1, 2))`, `list(range(3))`). `tuple(t)` on a proven tuple is not a copy. `deque(x)` is counted the same way when the call graph proves that the name comes from `collections` (including aliases); a literal `maxlen` keeps it $O(1)$. Lazy results (`zip`, `reversed`, `enumerate`, `range`, dict views) stay $O(1)$ until something materialises them. Copies inside lambdas and comprehensions are left to the rules that already handle those, and a larger allocation such as a 2D matrix still wins.

### 7.3 Built-in list sorting costs

For a receiver proven to be a built-in list, `list.sort()` is modelled with
Timsort's O(n log n) worst-case comparison bound, assuming O(1) primitive
comparisons. A `key` callback is evaluated once per element, so its established
cost is multiplied by O(n) and combined with the sorting cost. Unknown,
ambiguous, or dynamically rebound callbacks remain unresolved rather than
being assigned a guessed cost. The analyzer does not execute callbacks.

Unlike `sorted()`, `list.sort()` sorts the existing list in place and returns
`None`; it does not create a replacement sorted list. The time-cost model
therefore does not imply that the operation allocates a second result list.

### 7.4 Receiver-gated container method costs

Container method names alone do not establish built-in dispatch. The call
graph records compatible list, dict, set, tuple or standard-library deque
receivers based on literal/comprehension syntax, verified constructor origins,
or supported annotations and consistent local bindings. Annotations and
modeled list operations are assumptions, not runtime type checks. Conflicting
or unproven assignments (including nested branches, context-manager targets,
and annotated assignments with an unproven initializer) remain unresolved.
Alias resolution is bounded and flow-insensitive; complex inner scopes,
dynamic namespaces, conditional-only bindings, and inherited source-class
methods without an existing proven call target stay conservative.

For direct methods on established source classes, the indexed user method
takes precedence. A compatible built-in receiver is required for the container
cost model and associated sort/copy/insert operation hints. In particular,
list index-based pop shifts differ from dictionary and set removal (average
constant time under the usual hashing assumptions). The analyzer does not
execute user code or constructors to establish a receiver.


Abstract container interfaces are modelled as contracts, not as data
structures. A proven annotation origin for `collections.abc` `Sequence`,
`MutableSequence`, `Mapping`, `MutableMapping`, `Set` or `MutableSet` (and the
matching `typing` aliases) establishes that the operation exists. No bound is claimed for
any of them: a conforming implementation may override `count`, `index`,
`insert`, `remove`, `reverse`, `append`, `add`, `get`, `setdefault`, `pop` or
`keys`, so every interface operation stays unresolved and the scope becomes
`PARTIAL` with a reason that names the interface. The call also stays in the
call graph's unresolved list, so a module with one of these calls is never
reported as call-graph complete.
`collections.abc` `Set` and `MutableSet` declare no `copy`, so `copy` is not
interface evidence at all.

A local value assigned to an annotated name is not trusted either, and that is a
deliberate tradeoff rather than an oversight: `xs: MutableSequence[int] = []`
followed by `xs.append(1)` stays unresolved even though the list is visible on
that line, because the same name may also hold the parameter the caller passed,
or a later assignment. Trading that precision for a cost that cannot be wrong is
the point of this model.

Three expression paths stay outside this evidence and are handled by the
existing scanners, so an abstract annotation alone does not make them
unresolved: a subscript `x[0]`, a membership test `k in x`, and iteration
`for y in x`. Each can still return a concrete or linear answer. Bringing them
under this evidence is separate work.

Evidence is withdrawn when the annotation name is shadowed, and when a visible
source subclass of the interface exists: a plain one, one that reaches it
through an import alias or a generic base such as `S[int]`, or one that derives a
narrower interface of the same family such as `MutableSequence` where `Sequence`
is annotated. A base reached through a module-level alias (`Base = Sequence`,
then `class Window(Base)`) is not detected, so the annotation keeps its evidence,
and neither is a base that is not a name or an attribute chain, such as a call.
Built-in generic annotations keep their concrete bounds. Tests:
`backend/tests/test_abstract_container_evidence.py`.

An annotation is resolved where Python evaluates it: a parameter or return
annotation in the scope that encloses the `def` - the module, a method's class
body, or the enclosing function - and a local variable annotation in its own
function body. The root of the expression is the name that decides it, so
`t.Sequence` and `t.Sequence[int]` stand or fall with `t`. Every binding form of
that name withdraws the evidence: a parameter, an assignment, a `for`, `with` or
`except` target, an import, a nested `def` or `class`, an assignment expression,
`global`/`nonlocal`, `del`, or a `match` capture. So does a rebinding later in
the same scope, which errs toward unresolved. A quoted forward reference, a union
such as `Sequence[int] | None`, a call or a tuple is not followed and proves
nothing.

A class body is its own namespace. A name the class body binds - an import, an
assignment, a `def` or `class` name, a loop, `with` or `except` target, an
assignment expression, `del` or a `match` capture - is what a method's annotation
sees. A name the class body only annotates binds no value there, but it still
belongs to the class body for Python's lookup, so it is resolved in the class
body's own namespace and then the module, never in the function that contains
the class. A name the class body does not
mention at all is looked up in the enclosing function and then the module, which
is the closure a class body inside a function has.

### 7.5 Operand-sized operations without a call

Some syntax walks or copies its operands without calling anything. `OperationAnalyzer` records it with a symbolic operand size (`backend/app/analyzers/operand_costs.py`), and `CostComposer` turns the size into a bound:

| Operation | Time | New space |
|---|---|---|
| `[*a, *b]`, `(*a, *b)`, `{*a, *b}` | O(n + m) | O(n + m) |
| `s \| u`, `s ^ u` | O(n + m) | O(n + m) |
| `s & u`, `s &= u` | O(min(n, m)) | O(min(n, m)) |
| `s - u` | O(n) | O(n) |
| `s \|= u`, `s ^= u` | O(m) | O(m) |
| `s -= u` | O(m) | O(1) |
| `a == b`, `a != b` on lists | O(min(n, m)) | O(1) |

- **Evidence:** set operators and list equality are priced only when both operands are established as built-in sets or lists. Unpacking always iterates its operand, so it needs no type evidence. Hashing and comparing one element are unit cost.
- **Sizes:** the same input always has the same size, so `[*a, *a]` is O(n). A fixed-size operand adds nothing. A local bound once is followed to the input it was built from.
- **Symbols:** an input gets its own symbol where two inputs meet in one operation or where a loop repeats the operation. Otherwise the bound uses `n`, as sequential calls do. The evidence record names the input behind each symbol.
- **Loops:** the cost is multiplied by every loop and comprehension clause that repeats the operation. In `res = [*res, x]` the copied list grows on each pass, so the loop is O(n²).
- **Not priced:** dictionary unpacking and `dict | dict`, `frozenset` operands, comparisons other than list `==` and `!=`, starred assignment targets (`first, *rest = a`), and set operators or equality with an operand of unproven type.

Regression tests: `test_operand_sized_operations.py`.

---

## 8. Interprocedural Cost Composition

`CostComposer` in `backend/app/analyzers/cost_composer.py` traverses the call graph in reverse topological order (callees before callers), composing function costs into caller frames:

1. **Sequential Helper Invocations**: When a caller executes multiple independent helper functions sequentially, the composed complexity is dominated by the asymptotically largest helper:
   $$\text{Cost} = \max(O_{\text{helper1}}, O_{\text{helper2}})$$
2. **Helper Invocations in Loops**: When a helper with complexity $O(k)$ is invoked inside a loop running $n$ times:
   $$\text{Cost} = n \times O(k)$$
   *(e.g. an $O(n)$ helper called inside an $O(n)$ loop results in $O(n^2)$).*
   **Comprehensions in Loops**: A list, set or dict comprehension inside an explicit loop is charged what the equivalent nested `for` loops would be: the product of its own clauses and of every loop or enclosing comprehension clause that repeats it. An $O(n)$ comprehension in an $O(n)$ loop costs $O(n^2)$ time. Peak space is not multiplied, because rebuilding a temporary collection does not keep earlier ones alive. A clause of unproven size keeps the $O(n)$ model. Direct accumulation (`rows.append([... for ...])`) is not yet reflected in peak space. Regression tests: `test_comprehension_loop_cost.py`.
3. **Unresolved External Calls**: When a function invokes an unresolvable external function or unknown dynamic method without a cost model, the cost composer records an `UnresolvedCostItem` and downgrades completeness.
4. **Deferred Callee Bodies**: Calling a generator, coroutine or async-generator function does not run its body. `CostComposer._resolve_call_site_cost()` charges only the eagerly evaluated call arguments until the body is driven:

   | Callee `func_type` | Body charged when the call site is | Otherwise |
   |---|---|---|
   | `"generator"` | consumed: a proven direct `yield from` delegate, the iterable of `for`, an eager list/set/dict comprehension, or the argument of `list`, `set`, `tuple`, `sum`, `iter`, `next`, `sorted`, `enumerate`, `zip` | $O(1)$ object creation plus argument cost |
   | `"async_function"` | directly awaited (`await f(...)`) | $O(1)$ coroutine creation plus argument cost |
   | `"async_generator"` | advanced: the iterable of `async for`, an eager async list/set/dict comprehension, or the argument of `anext` | $O(1)$ object creation plus argument cost |

   A generator expression (sync or async) is lazy and does not consume its iterable. Full async consumption uses the finite-source rules in §5.3. Lazy async generator expressions retain the existing unresolved cardinality diagnostic without charging the source generator body at creation. A single `next()`/`anext()` advancement is charged with the full body cost as a conservative upper bound. Regression tests: `test_async_generator_deferred_execution.py`.


5. **Generator delegation (`yield from`)**: Direct, unambiguous local generator calls compose the delegate's full iteration cost, not merely the cost of creating its iterator. Nested delegation composes transitively; callers that only create a generator still pay eager argument evaluation and object creation. Fixed built-in iterable literals and empty built-in constructors have constant advancement cost; a proven built-in `range` with one unchanged integer-size parameter and fixed endpoints/stride has a linear upper bound under that integer-input assumption. Operand evaluation is counted separately. Dynamic iterators, generator factories, shadowed or rebound targets, recursive delegation without an exhaustion bound, and unsupported argument forms remain unresolved; full consumers inherit unresolved delegation costs.

   The CFG evaluates the operand once, summarizes repeated advancement through a suspend/resume back edge, distinguishes exhaustion (`StopIteration`) from candidate exceptions, and routes candidate exceptions through enclosing handlers and cleanup. Proven empty iterables exhaust without suspension. This is a static CFG summary, not a complete simulation of the iterator protocol: injected `send`, `throw`, `close`, exact delegate termination and returned values are not modeled. Nonempty/dynamic delegation therefore retains PARTIAL CFG status independently of its cost status. Source-level decision counts are not incremented for the synthetic delegation loop. No analyzed code is executed. Regression tests: `test_yield_from_delegation.py`.

---

## 9. Confidence and Completeness Semantics

The analyzer distinguishes between **Confidence in the derived bound** and **Completeness of the analysis**.

### 9.1 Confidence Classifications

| Confidence Level | Description and Triggers |
|---|---|
| `HIGH` | Fully modeled call graph, known loop/recurrence bounds, and complete operation cost models. |
| `MEDIUM` | Heuristic approximations used (e.g. dependent loop bounds inferred with symbolic heuristics). |
| `LOW` | Syntax errors, unmodeled dynamic operations, or unresolvable call edges. |
| `UNSUPPORTED` | Recurrence or control structure cannot be proven statically. |

### 9.2 Analysis Status Classifications

| Status | Meaning | Conditions |
|---|---|---|
| `COMPLETE` | Analysis completed with no unresolved calls or missing cost models. | `call_graph_complete == True`, `cost_model_complete == True`, `confidence != "UNSUPPORTED"` |
| `PARTIAL` | Analysis completed partially with identified limitations or unresolved external calls. | Unresolved calls or operations exist, but valid partial bounds were derived. |
| `UNSUPPORTED` | Analysis could not safely determine an asymptotic bound. | Recurrence relation is unsupported or non-standard. |
| `LEGACY_RECORD` | Record created prior to schema 1.1 or parser failure. | Assigned by `AnalyzeResponse` model validator when `analysis_schema_version is None` and `analysis_status is None`. |

> [!IMPORTANT]
> The `LEGACY_RECORD` status is an internal Pydantic compatibility validator fallback. When `AnalysisService` handles parser or syntax errors, it returns an `AnalyzeResponse` without setting `analysis_schema_version` or `analysis_status`, triggering this fallback. Normal successful analyses always emit schema version `"1.1"` with `COMPLETE`, `PARTIAL`, or `UNSUPPORTED`.

---

## 10. Scope Discovery and Canonical Ordering

`ScopeDiscovery` in `backend/app/analyzers/scope_discovery.py` discovers every procedural and container scope in strict lexical preorder (document source order):

1. **Canonical Scope Types**:
   - `module`: The root file scope (exactly one per submission, `scope_id = "<module>"`).
   - `function`: Top-level or nested functions.
   - `method`: Functions defined within a class body.
   - `class_body`: Class body definitions. The public scope type is canonically `class_body` (matching `PublicScopeType` in `backend/app/schemas/metrics.py` and `backend/app/analyzers/scope_discovery.py`), distinguishing class definition suites from functions, methods, and modules.
2. **Deterministic Preorder Invariant**: Scopes are indexed strictly by their occurrence in the AST:
   - Downstream metrics engines (CFG, Halstead, Structural) preserve this exact canonical sequence.

### Statement-Level Implicit Exception Sources (table v1.4)

Implementation sources: `backend/app/analyzers/implicit_exceptions.py` and
`backend/app/analyzers/cfg_builder.py`.

For statements evaluated inside an enclosing `try`, `finally` or `with`, the CFG builder records conservative exceptional edges that start at the basic block evaluating the statement (issue #199). The versioned table in `backend/app/analyzers/implicit_exceptions.py` defines the modeled operations. Built-in exception classes from the table are assigned only when the receiver, operands, and index/slice bounds are proven to use built-in semantics (literal values, displays, or unshadowed built-in constructors). Otherwise the source stays an unknown candidate so custom properties, descriptors, and dunder overrides can still raise types outside the table:

| Operation | Conservative exception classes when built-in semantics are proven |
|---|---|
| Subscription `a[i]` (load/store/delete) | `IndexError`, `KeyError`, `TypeError` |
| Slicing `a[i:j]` | `TypeError` (slice store/delete: candidate) |
| Attribute access `a.b` (load/store/delete) | `AttributeError` |
| Arithmetic, unary and ordering comparisons | `TypeError`, `ZeroDivisionError`, `OverflowError`, `ValueError` (shifts: `TypeError`, `ValueError`) |
| Membership tests `in` / `not in` | candidate (unknown) |
| Calls (dynamic calls and unproven built-in calls) | candidate (unknown) |
| `for` iteration and comprehension/generator-expression iterables | `TypeError` |
| Async iterator acquisition (`__aiter__`) | candidate (unknown) |
| Async iterator advancement (`async for`, asynchronously consumed async generator expressions and comprehensions) | candidate (unknown) |
| Iterable unpacking | `TypeError`, `ValueError` |
| `with` context entry | candidate (unknown) |
| `async with` context entry (`__aenter__`) | candidate (unknown) |
| `async with` context exit (`__aexit__`) | candidate (unknown); none for a source-defined `__aexit__` proven not to raise |
| `await` | candidate (unknown) |

Operations are omitted only when literal syntax proves they cannot fail (for example `1 + 2`, `[1, 2][0]`, `len([1])`, `for i in range(3)`, or unpacking a same-length display). Built-in names bound anywhere in the module are not trusted. An unproven receiver such as `data.attr`, `left + right`, `data[0]`, or `for item in data` remains a candidate with unknown type.

Generator expressions are iterable but not sized: `len(item for item in data)` is a `TypeError` candidate, and creating a generator expression evaluates only its outermost iterable. For synchronous generator expressions, consumers such as `for`, `list`, `sum`, `any`, and `all` cause the analyzer to inspect the element expression, filters, and nested generator iterables. An async generator expression whose leftmost clause uses `async for` acquires that clause's iterator during expression creation, but defers advancement and the rest of its body until asynchronous consumption; synchronous consumers do not advance it. A generator expression that is only stored, returned, or passed to an unknown call is reported as deferred/unmodeled and keeps an unknown exception candidate so later consumption cannot disappear from the CFG.

Routing reuses explicit-raise dispatch: a handler that catches every possible class stops propagation (labelled `matched`); a handler that catches only some possible classes, an unresolved handler, `except*`, or an unknown-type candidate keeps later handlers and the unhandled path reachable (labelled `candidate`). Edges pass through active `finally` and `with` cleanup contexts inside-out. Async iterator acquisition (`__aiter__`) and advancement (`__anext__`) are separate unknown sources: `StopAsyncIteration` from advancement follows normal exhaustion, while acquisition failures remain routable to enclosing handlers. Context-entry failures do not pass through that same manager's cleanup. Each item in a multi-manager `async with` is modeled at its own entry point, so a later entry failure unwinds only earlier managers, in reverse order. Async context-exit failures are candidate outcomes from both normal and specialized cleanup blocks; they route through enclosing handlers and outer cleanup and replace the pending transfer on the failure path without re-entering the same manager. Async comprehension advancement is exposed as an unknown candidate on its containing statement; the separate comprehension graph remains `PARTIAL` for async suspension/cardinality. Unknown calls and dynamic protocols stay candidates and are never given a fabricated exception type.

Limitations: a `try` whose body has modeled sources reports a versioned "conservative candidates" limitation; a body with unmodeled operations (`import`, `match` patterns, decorator application, deferred generator-expression execution, exception injection at `yield`) keeps the coarse try-entry candidate dispatch and reports which operations were not modeled. Async protocol implementations remain unknown because proving them would require executing user code; the exception is a source-defined `__aexit__` whose result is proven from syntax, described in the next section. Statement bodies that provably cannot raise keep their handlers unreachable. Implicit exceptions raised outside any `try`/`finally`/`with` are not drawn, since they simply leave the scope. Regression tests: `test_cfg_implicit_exceptions.py` and `test_comprehension_cfg.py`.

### Exception Suppression by Source-Defined Context Managers

A `with` block swallows an exception exactly when the manager's `__exit__` returns a true value (`__aexit__` for `async with`). For classes defined in the analyzed source, `backend/app/analyzers/context_managers.py` establishes that value from syntax alone (issue #321). No manager is instantiated and no method is executed.

| Requirement | Proven | Left unresolved |
|---|---|---|
| Receiver | `with Guard():`, or a name bound only to `Guard()` calls in the same scope | parameters (annotated or not), `self`, factories, conflicting or `nonlocal` bindings, `as (a, b)` targets |
| Class | one unconditional class whose bases are all source classes (C3 order) | imported or computed bases, unknown class decorators, custom metaclasses, `__new__` |
| Methods | plain `def __enter__`/`__exit__`, or `async def __aenter__`/`__aexit__`, accepting the protocol's arguments | decorated, generator, reassigned, redefined or missing methods; a plain `def __aexit__` |
| Mutation | none found | writes to the method, `__class__` or `__bases__`; `setattr`; the method named in a string (`mock.patch.object`); the class passed to a call; `globals()`/`exec` writes |
| Return value | every `return`, and falling off the end, has one truth value built from a constant, `not` of a constant, or no value | names, calls, comparisons, `and`/`or`, or paths that disagree |

Routing:

- **Suppressing**: the exception runs the cleanup and continues after the `with` statement. The edge is labelled `suppressed by Guard.__exit__ (line N)`.
- **Propagating**: the exception runs the cleanup and leaves the block. The cleanup edge is labelled `not suppressed by Guard.__exit__ (line N)`.
- **Exit method that may itself raise** (its body has an operation from the implicit-exception table, `raise` or `assert`): the CFG is partial. A suppressing manager then keeps a `(candidate)` suppression edge and a propagation edge, because its own exception can escape.
- **Unresolved**: unchanged. The exception propagates and the CFG is partial with the "cannot be statically proven" limitation.

`return`, `break`, `continue` and normal completion always run the cleanup and ignore the result. Implicit exceptions in the block follow the same routes but remain candidates, so the CFG is partial. Regression tests: `test_cfg_context_manager_suppression.py`.

   - UI views (e.g. `ScopeMetricsTable.tsx`) rely on this ordering for predictable user navigation.

---

## 11. CFG, Cyclomatic, Structural, and Halstead Metrics Integration

In addition to algorithmic asymptotic analysis, the workbench integrates a comprehensive unified metrics pipeline (`backend/app/analyzers/metrics_pipeline.py`).

### 11.1 Metric Module Breakdown

| Module | Source File | Core Responsibilities |
|---|---|---|
| **CFG Builder** | `backend/app/analyzers/cfg_builder.py` | Basic block graph construction, branch edges, short-circuit boolean sub-blocks, cyclomatic complexity calculations ($M = E - N + 2P$). |
| **Structural Analyzer** | `backend/app/analyzers/structural_analyzer.py` | AST node distribution, statements, expressions, parameter counts, and control nesting depth. |
| **Halstead Analyzer** | `backend/app/analyzers/halstead_analyzer.py` | AST-normalized token inventories ($\eta_1, \eta_2, N_1, N_2$), volume, difficulty, theoretical effort, and bug estimates. |
| **Correlation Engine** | `backend/app/analyzers/correlation_engine.py` | Pearson and Spearman rank correlation across 5 metric dimensions. |
| **Project Summary** | `backend/app/analyzers/project_summary.py` | Project-wide aggregation, procedural averages, and diagnostic segregation. |

**Chained-comparison CFG semantics.** Supported chained comparisons (including
`not`-prefixed forms and chains directly inside `and`/`or` expressions) are decomposed
into source-ordered `short_circuit_header` blocks in `if`, `while`, `assert`, and
`match` guard positions. Each intermediate comparison continues on `branch_true` and
short-circuits on `branch_false` (inverted to the true target when negated). Non-atomic
operands are captured once into hidden internal temporaries to preserve evaluation order
without mutating the input AST or executing comparison methods. Chained comparisons in
non-branching/value positions (e.g. assignments, returns, calls, `assert` messages),
wrapped inside arbitrary `BoolOp` sub-expressions, or containing embedded branching
operands remain conservatively summarized with `PARTIAL` status. Static edges reflect
structural reachability, not runtime truth values.

**Exception-group CFG semantics.** `try`/`except*` blocks use explicit `except_group_match` dispatch, `except_group_residual` blocks, and an `except_group_continuation` block after the handlers. Static `ExceptionGroup`/`BaseExceptionGroup` literals are split by the compatible handler types in clause order; matched subgroups dispatch to their handlers, unmatched subgroups propagate to the residual path (through outer handlers or `finally` cleanup, otherwise to exit), and successful handlers continue after all clauses. Exceptions raised inside an `except*` handler are captured into a deferred final outcome that combines with unmatched residual subgroups after all sibling clauses run, then propagates to outer handlers or exit. Handler types that name an exception-group wrapper class are invalid for `except*`, are not treated as subgroup matches, and mark the CFG `PARTIAL` with a limitation. Nested groups are matched recursively. Unknown raised exceptions, unresolved group members, and unresolved handler types keep conservative candidate edges to every handler plus a candidate residual path, and mark the CFG `PARTIAL` with a limitation. Ordinary `try`/`except` dispatch is unchanged. No user exception class is constructed or executed.

**Generator suspension and protocol CFG semantics.** Each modeled `yield` adds a `yield_suspension` block with `yield_suspend` and `yield_resume` edges. For a synchronous generator's local `yield`, the same suspension also has three explicit, external candidate transitions:

| Edge | Destination / interpretation |
|---|---|
| `yield_resume` | Normal advancement (`next`), to the continuation. |
| `yield_send` | Value injection, to the same continuation; the value is unknown and not evaluated. |
| `yield_throw` | A synthetic exception-entry block, dispatched to candidate compatible handlers or through cleanup to exit if unhandled. The external exception type is unknown; a proven catch-all stops outward dispatch. |
| `yield_close` | A synthetic exception-entry block with built-in `GeneratorExit` ancestry, dispatched through compatible handlers, `finally` and context-manager cleanup. Unhandled `GeneratorExit` terminates the generator. |

These events are alternatives at an **already suspended** local yield, not evidence that a particular call site executes any event. They do not add source-level decisions. The full reachable multigraph includes all event edges in `E − N + 2`, while the source decision count remains independent; the CFG is `PARTIAL`, reports a provisional decision-based score and the signed discrepancy, and has no unqualified risk rank. The same static suspension rules apply on condition and loop paths:
**Local group evidence.** A function can assign a group to a local name and later use it in `raise group` or as a nested member. The assignment (optionally annotated) must precede the use in the same or an enclosing statement body. The resolver requires one binding and one read, counting closure references too. It follows group constructors with a literal string message and a nonempty list or tuple of exception instances. Literal sequences support starred expansion and same-kind concatenation in source order. A single-use local tuple literal can supply members. For example, `members = (ValueError(), KeyError())` followed by `group = ExceptionGroup("g", [*members, TypeError()])` and `raise group` uses the same ordered splitting and residual handling as the inline list.

Reassignment, aliases, mutation, local lists, unknown returns, dynamic expansion and unsupported transformations keep candidate handler and residual edges with `PARTIAL` status. Even one unresolved member prevents precise splitting. Analysis inspects syntax and trusted type identities only. It never runs constructors or calls user-defined splitting methods.

**Generator suspension CFG semantics.** Each modeled `yield` adds a `yield_suspension` block with `yield_suspend` and `yield_resume` edges. The rules below were verified against `backend/app/analyzers/cfg_builder.py` at commit `a3a442f` with `backend/tests/test_cfg_generators.py`.

- **Conditional expressions.** In return, expression, assignment, `assert` test and `if` test positions, the condition is evaluated first and a `yield` in a result branch suspends only on that branch's path. Nested conditional expressions follow the same rule.
- **`while` tests.** A test containing `yield` gets its own entry block. Loop back edges and `continue` return to that block, so every iteration suspends and resumes before the test is decided.
- **Boolean operators.** In expression, assignment and return statements, including nested operands and call arguments, `and`/`or` are split into branches, so a later `yield` suspends only on the path that reaches it.
- **Still `PARTIAL`.** A `yield` that a Boolean operator may skip in an `if` or `assert` test, an `assert` message, a later chained-comparison operand, a conditional-expression branch, or a position that is not split into branches (such as a `for` iterable or an f-string); a chained comparison or Boolean operator that contains a `yield` in a `while` test; a yielding conditional-expression branch in an `assert` message, a later chained-comparison operand, or a position that is not split into branches (such as a `for` iterable or an f-string). `yield from` keeps its delegation limitation (§8).

The protocol abstraction does not infer caller identity, injected values or exact thrown types, distinguish created/running/closed lifecycle states, model a non-`None` initial send, or track the closing state across subsequent yields (yielding during close can produce `RuntimeError` in the caller). Dynamic exception handlers and context-manager suppression retain their conservative limitations. Async-generator `asend`, `athrow`, `aclose` and exact delegate protocol forwarding remain explicitly `PARTIAL`; proven-empty delegates have no suspension. No submitted code or generator is executed. Regression coverage: `backend/tests/test_cfg_generators.py` and `backend/tests/test_yield_from_delegation.py`.

### 11.2 Execution Paths and Runtime Integration

The HTTP analysis endpoint (`POST /api/analyze`) processes incoming submissions through two distinct runtime execution paths depending on whether syntax parsing succeeds:

```text
Path A: Successful Parsing
--------------------------
POST /api/analyze
       |
       v
AnalyzeRequest
       |
       v
AnalysisService.analyze_code()
       |
       v
SafeASTParser.parse_code()
       |
       v
Successful AST (ast.Module)
       |
       v
ComplexityAnalyzer.analyze()
       |
       v
UnifiedMetricsPipeline.run()
       |
       v
AnalyzeResponse
(scope_metrics, project_metrics populated)
```

```text
Path B: Parsing Failure
-----------------------
POST /api/analyze
       |
       v
AnalyzeRequest
       |
       v
AnalysisService.analyze_code()
       |
       v
SafeASTParser.parse_code()
       |
       v
Syntax / Resource Error (SyntaxErrorInfo)
       |
       v
Early error-response return
(AnalyzeResponse with success=False, error populated)
```

#### Runtime Sequence Distinctions

1. **Successful Parsing Path**:
   - `AnalysisService.analyze_code()` delegates source text to `SafeASTParser.parse_code()`.
   - On successful validation and tree creation, `AnalysisService` passes the parsed AST to `ComplexityAnalyzer.analyze()`.
   - `ComplexityAnalyzer.analyze()` immediately executes `UnifiedMetricsPipeline.run(tree)`.
   - The returned `scope_metrics` and `project_metrics` populate the top-level `AnalyzeResponse`.
   - These dynamic metrics are serialized in the HTTP 200 response body for frontend consumption.
2. **Parsing Failure Path**:
   - If `SafeASTParser.parse_code()` encounters a Python syntax error or violates resource limits (length, lines, node count, or depth), it returns a structured `SyntaxErrorInfo`.
   - `AnalysisService.analyze_code()` constructs an early error `AnalyzeResponse` immediately and returns it.
   - **Crucially, neither `ComplexityAnalyzer.analyze()` nor `UnifiedMetricsPipeline.run()` is invoked on a failed parse.**
   - While the Pydantic `AnalyzeResponse` schema specifies default values (`scope_metrics = []` and `project_metrics = None`), their presence in the schema contract does not indicate that the metrics pipeline ran for a failed parse.
   - Therefore, the metrics pipeline does **not** run for every HTTP request, and HTTP responses indicating syntax errors (`success: false`) do not contain dynamically populated metrics.
3. **Database Persistence Boundary**:
   - Phase 1B.2 metrics (`scope_metrics` and `project_metrics`) are computed per request and returned in the HTTP response.
   - They are saved with the analysis result in the `comparison_snapshot` and `analysis_snapshot` columns of `AnalysisResult` (`backend/app/models/models.py`), and are not recomputed when a record is retrieved.

### 11.3 Acceptance Consideration 14 Reconciliation

> [!IMPORTANT]
> **Maintainer Clarification on Acceptance Consideration 14**:
> Acceptance Consideration 14 in Issue #22 originally noted:
> *"CFG and Phase 1B.2 metrics are not described as integrated into the published HTTP analysis path."*
>
> However, verification of the authoritative published repository baseline establishes that **CFG and Phase 1B.2 metrics ARE actively integrated into the published HTTP analysis path for all successfully parsed submissions**:
> 1. `AnalysisService.analyze_code()` invokes `SafeASTParser.parse_code()`.
> 2. On parse success, `AnalysisService` passes the AST to `ComplexityAnalyzer.analyze(tree)`.
> 3. `ComplexityAnalyzer.analyze()` directly executes `UnifiedMetricsPipeline.run(tree)` on line 36 of `backend/app/analyzers/complexity_analyzer.py`.
> 4. `ComplexityAnalyzer` assigns the dynamically computed metrics to `scope_metrics=scope_metrics` and `project_metrics=project_metrics` in `AnalyzeResponse` (lines 185–186).
> 5. The `/api/analyze` route returns this populated `AnalyzeResponse` directly over HTTP.
>
> In accordance with open-source engineering standards, the published source implementation is authoritative and takes precedence over contradictory issue acceptance text. The architecture documentation accurately records the verified integration status. (Note: The GitHub issue body, assignment, and labels are left untouched in this repository contribution; the issue-text discrepancy is recorded here for maintainer clarification.)

### 11.4 ProjectMetricsSummary Architecture and Diagnostic Segregation

The project-level metrics summary is modeled by `ProjectMetricsSummary` in `backend/app/schemas/metrics.py`. It summarizes scope counts, procedural averages, and diagnostic populations across the entire module:

```python
class ProjectMetricsSummary(BaseModel):
    # Scope Breakdown
    total_scopes: int
    procedural_scopes: int
    module_scopes: int
    class_scopes: int

    # Structural Procedural Averages (Denominator = procedural_scopes)
    average_statement_count: Optional[float] = None
    average_ast_depth: Optional[float] = None
    average_control_nesting_depth: Optional[float] = None

    # Cyclomatic Procedural Average (Denominator = cyclomatic_evaluated_scopes)
    average_cyclomatic_complexity: Optional[float] = None
    cyclomatic_evaluated_scopes: int = 0

    # Fully Classified Halstead Procedural Averages (Coverage == FULL)
    average_halstead_volume: Optional[float] = None
    average_halstead_effort: Optional[float] = None
    halstead_volume_evaluated_scopes: int = 0
    halstead_effort_evaluated_scopes: int = 0

    # Partial-Coverage Diagnostic Populations (Coverage == PARTIAL)
    partial_coverage_volume_scopes: int = 0
    average_partial_halstead_volume: Optional[float] = None
    partial_coverage_effort_scopes: int = 0
    average_partial_halstead_effort: Optional[float] = None

    # Unclassified Syntax Diagnostic Population (Coverage == UNCLASSIFIED_SYNTAX)
    unclassified_syntax_scopes: int = 0

    # Correlation Analysis
    correlation: ProjectCorrelationReport
```

#### Key Architectural and Statistical Invariants

1. **Procedural Scope Denominators**:
   - `procedural_scopes` counts scopes of type `function` and `method` (including nested callables).
   - Structural averages (`average_statement_count`, `average_ast_depth`, `average_control_nesting_depth`) use `procedural_scopes` as their denominator. If `procedural_scopes == 0`, these averages remain `None` (`null` in JSON).
2. **Cyclomatic Scope Denominator**:
   - `cyclomatic_evaluated_scopes` tracks procedural scopes whose CFG analysis achieved `COMPLETE` status.
   - `average_cyclomatic_complexity` is computed strictly over `cyclomatic_evaluated_scopes`. If no procedural scopes achieve `COMPLETE` CFG status, the average is `None`.
3. **Halstead Population Segregation**:
   - To prevent mathematical corruption of metrics, the engine strictly segregates fully classified scopes from diagnostic partial-coverage scopes.
   - Fully classified procedural averages (`average_halstead_volume`, `average_halstead_effort`) include only procedural scopes with `syntax_coverage_status == "FULL"`. Their denominators are tracked independently by `halstead_volume_evaluated_scopes` and `halstead_effort_evaluated_scopes`.
   - **No Average Halstead Difficulty**: Halstead difficulty ($D = \frac{\eta_1}{2} \times \frac{N_2}{\eta_2}$) is a non-linear ratio metric representing program error-proneness per scope. It is intentionally omitted from project-level averaging in `ProjectMetricsSummary` to avoid mathematically meaningless aggregate difficulty values.
   - Partial-coverage populations (`partial_coverage_volume_scopes`, `partial_coverage_effort_scopes`) and their corresponding averages (`average_partial_halstead_volume`, `average_partial_halstead_effort`) are segregated into separate diagnostic fields.
   - Scopes with completely unclassified syntax are recorded in `unclassified_syntax_scopes` and excluded from all numerical Halstead averages.
4. **Statistical Correlation Dimensions**:
   - `correlation` contains a `ProjectCorrelationReport` evaluating co-variation between cyclomatic complexity and each of the 5 approved metric dimensions:
     1. `cyclomatic_vs_statement_count`
     2. `cyclomatic_vs_ast_depth`
     3. `cyclomatic_vs_control_nesting_depth`
     4. `cyclomatic_vs_halstead_volume`
     5. `cyclomatic_vs_halstead_effort`
   - All correlation coefficients reflect descriptive statistical association across eligible complete procedural scopes and carry an explicit disclaimer that correlation does not imply causality or predict runtime performance.

---

## 12. Test-to-Implementation Verification Map

Every technical claim in this document is verified against the upstream regression test suite:

| Behavior Family | Implementation Module | Regression Test Source | Verified Behaviors & Test Functions |
|---|---|---|---|
| **AST Parsing Boundary** | `ast_parser.py` | `test_complexity_analyzer.py` | Rejection of syntax errors (`test_syntax_error_handling`), resource-bounded parsing. |
| **Function Indexing** | `function_index.py` | `test_interprocedural.py` | Qualified names, shadowed variables (`test_shadowed_function_name`), module execution entrypoints (`test_top_level_executable_calling_function`). |
| **Call Graph Resolution** | `call_graph.py` | `test_interprocedural.py` | Single call (`test_helper_called_once_linear`), mutual recursion (`test_mutual_recursion_cycle_detection`), unresolved external calls (`test_unresolved_external_call`). |
| **Property Accessors** | `property_resolution.py`, `call_graph.py`, `cost_composer.py` | `test_property_receiver_resolution.py`, `test_property_accessor_costs.py`, `test_callable_property_resolution.py` | Receiver proof, setter and deleter costs, augmented assignment, unresolved accesses, two-stage callable property resolution. |
| **Dynamic Attribute Lookups** | `property_resolution.py`, `call_graph.py`, `cost_composer.py` | `test_dynamic_attribute_resolution.py` | Fallback hook (`test_missing_attribute_runs_getattr`), descriptors (`test_non_data_descriptor_read_runs_get`), literal `getattr` (`test_literal_getattr_call_reaches_the_method`), no execution (`test_analysed_hooks_are_never_executed`). |
| **Loop Progress Through Helpers** | `helper_progress.py`, `loop_analyzer.py`, `cost_evidence.py` | `test_loop_helper_progress.py` | Proven updates (`test_nonlocal_helper_that_divides_the_variable_is_logarithmic`), composition (`test_updates_in_one_direction_compose`), rejected updates (`test_unproven_updates_leave_the_loop_partial`), evidence (`test_evidence_names_the_helper_and_the_update`), no execution (`test_analysis_neither_runs_nor_changes_the_source`). |
| **Loop Analysis** | `loop_analyzer.py` | `test_complexity_analyzer.py`, `test_recurrence_regression.py` | Linear loop (`test_single_loop_linear`), nested loops (`test_nested_loops_quadratic`), halving while (`test_halving_while_loop_logarithmic`), binary search (`test_binary_search`). |
| **Recursion & Recurrence** | `recursion_analyzer.py`, `recurrence_solver.py` | `test_recurrence_regression.py`, `test_phase1a1_correctness.py` | Linear recursion (`test_linear_recursion`), exponential recursion (`test_exponential_recursion`), merge sort (`test_merge_sort_recurrence`), memoized recursion (`test_memoized_fibonacci_linear`). |
| **Operation Modeling** | `operation_analyzer.py` | `test_complexity_analyzer.py`, `test_interprocedural.py` | Matrix space allocation (`test_matrix_space_allocation`), string accumulation diagnostics (`test_string_accumulation_triggers_diagnostic`). |
| **Operand-Sized Operations** | `operand_costs.py`, `operation_analyzer.py`, `cost_composer.py` | `test_operand_sized_operations.py` | Reported cases (`test_reported_cases`), type evidence (`test_unproven_operands_are_not_priced`), loops (`test_loops_multiply_the_operation`), accumulators (`test_growing_accumulator`), symbolic arithmetic (`test_products_distribute_over_sums_and_keep_minimums`). |
| **Class-Definition Execution** | `function_index.py`, `call_graph.py`, `loop_analyzer.py`, `cost_composer.py` | `test_class_body_module_execution.py` | Class attribute initializers, bases, keywords, decorators and nested classes composed into the enclosing scope (`test_class_attribute_initializer_is_a_module_call_site`); method bodies stay deferred (`test_method_body_is_not_charged_as_class_body_execution`); metaclass/decorator/`__init_subclass__` disclosure (`test_custom_metaclass_is_disclosed`). |
| **Cost Composition** | `cost_composer.py` | `test_interprocedural.py` | Linear helper in linear loop (`test_helper_called_n_times_quadratic`), sequential helpers (`test_two_sequential_helpers`). |
| **Scope Discovery** | `scope_discovery.py` | `test_scope_discovery.py` | Canonical ordering (`test_exactly_one_module_scope`), AST immutability (`test_ast_not_mutated_by_discovery`). |
| **CFG & Cyclomatic** | `cfg_builder.py` | `test_cfg_builder.py`, `test_cfg_control_flow.py`, `test_cfg_cyclomatic.py`, `test_cfg_generators.py` | Basic blocks (`test_straight_line_statements`), control flow branching (`test_if_else_branching`), decision points (`test_boolean_and_short_circuit_sub_blocks`), generator suspension paths (`test_yield_in_while_condition_is_on_the_repeated_test_path`). |
| **Context-Manager Suppression** | `context_managers.py`, `property_resolution.py`, `cfg_builder.py` | `test_cfg_context_manager_suppression.py` | Proven results (`test_true_result_suppresses`, `test_false_result_propagates`), dynamic results (`test_unsupported_or_dynamic_result_stays_partial`), patched classes (`test_patched_or_rebound_class_stays_partial`), async dispatch (`test_async_exit_results`), no execution (`test_managers_are_never_instantiated_or_executed`). |
| **Structural Metrics** | `structural_analyzer.py` | `test_structural_metrics.py` | Node distribution (`test_case_01_empty_module`), control nesting (`test_try_except_finally_nesting`), iterative traversal (`test_iterative_deeply_nested_traversal`). |
| **Halstead Metrics** | `halstead_analyzer.py` | `test_halstead_metrics.py` | Tripartite coverage (`test_case_01_full_ordinary_function`), token normalization (`test_operand_type_segregation`). |
| **Unified Pipeline** | `metrics_pipeline.py` | `test_metrics_pipeline_integration.py` | End-to-end integration with `ComplexityAnalyzer` and `AnalyzeResponse`. |
| **Schema Invariants** | `app/schemas/analysis.py`, `app/schemas/metrics.py` | `test_metrics_schemas.py` | Validator enforcement (`test_analyze_response_existing_validators_functional`), backward compatibility (`test_analyze_response_backward_compatibility_construction`). |

---

## 13. Limitations and Unsupported Patterns

The analyzer does not guarantee exact bounds for:
- **Arbitrary External Code**: Third-party libraries (`numpy`, `pandas`) without explicit static cost models are marked as unresolved.
- **Dynamic Dispatch**: Method invocations on dynamically typed objects (`x.execute()`) where the receiver cannot be determined statically.
- **Unbounded `while` Loops**: `while` loops whose termination condition depends on complex runtime math, network I/O, or user input.
- **Higher-Order Callbacks**: Dynamic function passing or decorator wrapping that mutates signature semantics dynamically.
- **Runtime Wall-Clock Timing**: Static analysis does not measure hardware latency, cache misses, or GIL contention.

---

## 14. Contributor Extension Guide

When contributing new rules, adhere to the architectural layers:

| Target Contribution | Target Module | Verification Test Location |
|---|---|---|
| New parser limit or validation | `backend/app/analyzers/ast_parser.py` | `backend/tests/test_complexity_analyzer.py` |
| New callable or scope pattern | `backend/app/analyzers/function_index.py` | `backend/tests/test_scope_discovery.py` |
| New call-site resolution rule | `backend/app/analyzers/call_graph.py` | `backend/tests/test_interprocedural.py` |
| New loop construct (e.g. step size) | `backend/app/analyzers/loop_analyzer.py` | `backend/tests/test_recurrence_regression.py` |
| New recurrence relation pattern | `backend/app/analyzers/recurrence_solver.py` | `backend/tests/test_recurrence_regression.py` |
| New built-in or container cost | `backend/app/analyzers/cost_composer.py` | `backend/tests/test_interprocedural.py` |
| New CFG branch or AST visitor | `backend/app/analyzers/cfg_builder.py` | `backend/tests/test_cfg_control_flow.py` |
| New Halstead token categorization | `backend/app/analyzers/halstead_analyzer.py` | `backend/tests/test_halstead_metrics.py` |

## Unequal divide-and-conquer (Akra-Bazzi)

Recurrences `T(n) = T(b1 n) + T(b2 n) + ... + f(n)` with constant fractions `0 < bi < 1` are solved with the Akra-Bazzi theorem. `p` is the root of `sum bi^p = 1`, and for `f(n) = n^d log^k n` the bound is `n^p` when `p > d`, `n^d log^(k+1) n` when `p = d`, and `n^d log^k n` when `p < d`.

It applies only when all of these are proven; otherwise the result is `UNSUPPORTED`:

- The function has one parameter, and each call passes `n // m`, `k * n // m` or the `/` forms with `0 < k < m`, not all equal.
- Every call runs on the same path, the parameter is never reassigned, and there is a base case such as `if n <= 1: return`.
- The local work has no calls other than `range`, no conditional expressions or comprehensions, and builds no lists, sets, dicts or powers.

Assumptions and limits: subproblem sizes are rounded by floor or ceiling, which does not change the bound. A bound that depends on local work known only as an upper bound is reported as `O`, not `Θ`. Multiple parameters, mutual recursion, fractions held in variables, `int(...)` wrappers and memoized or looped recursion are not handled by this path.
