"""Exact matrix and vector operations with separate arithmetic checks."""

from itertools import combinations, permutations
import math

import sympy as sp

from services.computation.expressions import matrix, vector
from .parser import parse
from .result import answer, sampled


def _determinant(a):
    indexes = range(a.rows)
    return sum((-1)**sum(i > j for i, j in combinations(order, 2)) *
               math.prod(a[i, j] for i, j in enumerate(order)) for order in permutations(indexes))


def _rank(a, rank):
    def nonzero_minor(size):
        return any(_determinant(a.extract(rows, cols)) != 0
                   for rows in combinations(range(a.rows), size) for cols in combinations(range(a.cols), size))
    return (not rank or nonzero_minor(rank)) and not nonzero_minor(rank + 1)


def _show(value):
    if isinstance(value, sp.MatrixBase):
        return str(value.tolist() if value.cols > 1 else list(value))
    return str(value)


def matrix_operation(source):
    operation, _, payload = source.partition(" ")
    operation = operation.casefold()
    parts = payload.split(";")
    if operation in {"determinant", "det", "inverse", "eigenvalues", "rank", "transpose"} and len(parts) == 1:
        a = matrix(parts[0], parser=parse)
        if operation in {"determinant", "det", "inverse", "eigenvalues"} and a.rows != a.cols:
            raise ValueError("This operation requires a square matrix.")
        if operation in {"determinant", "det"}:
            value = a.det()
            step = "Eliminate entries below the diagonal; account for row swaps in the determinant."
            check = (lambda: sp.simplify(value - _determinant(a)) == 0, "Independent signed permutation sum.")
        elif operation == "inverse":
            if a.det() == 0:
                raise ValueError("A singular matrix has no inverse.")
            value = a.inv()
            identity = sp.eye(a.rows)
            step = "Row-reduce the augmented matrix [A | I] to [I | A inverse]."
            check = (lambda: a * value == value * a == identity, "Multiplication in both orders gives the identity.")
        elif operation == "eigenvalues":
            multiplicities = a.eigenvals()
            value = sp.FiniteSet(*multiplicities)
            shown = ", ".join(f"{root} (multiplicity {count})" for root, count in multiplicities.items())
            x = sp.Symbol("lambda")
            characteristic = a.charpoly(x).as_expr()
            product = sp.prod((x - root)**count for root, count in multiplicities.items())
            return answer("matrices", value, f"Form the characteristic polynomial: {characteristic}.",
                          "Find its roots with their algebraic multiplicities.", display=shown,
                          latex=",\\quad ".join(sp.latex(root) + rf"\ (m={count})" for root, count in multiplicities.items()),
                          check=(lambda: sum(multiplicities.values()) == a.rows and sampled(characteristic, product),
                                 "Compare the product of the reported roots with the characteristic polynomial."))
        elif operation == "rank":
            value = a.rank()
            step = "Row-reduce and count the pivot columns."
            check = (lambda: _rank(a, value), "Check nonzero minors at the reported rank and zero minors above it.")
        else:
            value = a.T
            step = "Exchange row and column indices."
            check = (lambda: value.shape == (a.cols, a.rows) and
                     all(value[j, i] == a[i, j] for i in range(a.rows) for j in range(a.cols)),
                     "Each entry of the transpose is checked against its swapped index.")
    elif operation in {"multiply", "solve"} and len(parts) == 2:
        a = matrix(parts[0], parser=parse)
        if operation == "multiply":
            b = matrix(parts[1], parser=parse)
            if a.cols != b.rows:
                raise ValueError("Matrix multiplication requires A columns to equal B rows.")
            value = a * b
            step = "Take each row of A dotted with each column of B."
            check = (lambda: value.shape == (a.rows, b.cols) and
                     all(value[i, j] == sum(x * y for x, y in zip(a.row(i), b.col(j)))
                         for i in range(a.rows) for j in range(b.cols)), "Recompute each entry as a scalar dot product.")
        else:
            b = vector(parts[1], parser=parse)
            if a.rows != a.cols or a.rows != b.rows or a.det() == 0:
                raise ValueError("Use an invertible square matrix and a matching right-hand-side vector.")
            value = a.LUsolve(b)
            step = "Solve A*x = b by elimination and back substitution."
            check = (lambda: a * value == b, "Substitute the vector into the original system A*x = b.")
    else:
        raise ValueError("Use matrix determinant, inverse, eigenvalues, rank, transpose, multiply or solve.")
    return answer("matrices", value, f"Start with A = {a.tolist()}.", step, check=check, display=_show(value))


def vector_operation(source):
    operation, _, payload = source.partition(" ")
    operation = operation.casefold()
    parts = payload.split(";")
    a = vector(parts[0], parser=parse)
    if operation in {"norm", "normalize"} and len(parts) == 1:
        norm = a.norm()
        if operation == "normalize" and norm == 0:
            raise ValueError("A zero vector cannot be normalized.")
        if operation == "norm":
            return answer("vectors", norm, f"Square and sum the components of {list(a)}, then take the square root.",
                          check=(lambda: norm >= 0 and sp.simplify(norm**2 - sum(v**2 for v in a)) == 0,
                                 "Check the square of the length against the sum of squares."))
        value = a / norm
        return answer("vectors", value, f"Divide each component by the Euclidean norm {norm}.", display=_show(value),
                      check=(lambda: sp.simplify(value.dot(value)) == 1 and value * norm == a,
                             "Check unit length and recover the original vector."))
    if len(parts) != 2 or operation not in {"dot", "cross", "add", "projection", "angle"}:
        raise ValueError("Use vector dot, cross, add, norm, normalize, angle or projection.")
    b = vector(parts[1], parser=parse)
    if a.rows != b.rows:
        raise ValueError("Vector dimensions must match.")
    if operation == "dot":
        value = a.dot(b)
        step = "Multiply corresponding components and sum the products."
        check = (lambda: value == (a.T * b)[0], "Compute the same scalar by row and column multiplication.")
    elif operation == "add":
        value = a + b
        step = "Add corresponding components."
        check = (lambda: value - b == a, "Subtract the second addend from the result.")
    elif operation == "cross":
        if a.rows != 3:
            raise ValueError("Cross products require two three-dimensional vectors.")
        value = a.cross(b)
        step = "Compute the oriented minors of the two vectors."
        check = (lambda: value == sp.Matrix([_determinant(sp.Matrix.vstack(unit.T, a.T, b.T)) for unit in sp.eye(3).columnspace()]),
                 "Check each component against its independent signed determinant.")
    elif operation == "projection":
        if b.dot(b) == 0:
            raise ValueError("Cannot project onto a zero vector.")
        value = b * (a.dot(b) / b.dot(b))
        step = "Scale b by the ratio (a dot b) / (b dot b)."
        check = (lambda: sp.simplify((a - value).dot(b)) == 0 and value.row_join(b).rank() == 1,
                 "The residual is perpendicular to b and the projection lies along b.")
    else:
        norm_product = a.norm() * b.norm()
        if norm_product == 0:
            raise ValueError("The angle of a zero vector is undefined.")
        value = sp.acos(a.dot(b) / norm_product)
        step = "Take arccos of the dot product divided by both norms. The result is in radians."
        check = (lambda: 0 <= value <= sp.pi and sp.simplify(sp.cos(value) * norm_product - a.dot(b)) == 0,
                 "Substitute the angle in the cosine and dot-product identity.")
    return answer("vectors", value, f"Start with {list(a)} and {list(b)}.", step, check=check, display=_show(value))
