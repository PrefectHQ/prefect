"""Benchmarks for in-memory block schema reconstruction and checksum lookup."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from prefect.server.models.block_schemas import (
    _construct_full_block_schema,
    _find_block_schema_via_checksum,
)
from prefect.server.schemas.core import BlockSchema, BlockType

if TYPE_CHECKING:
    from pytest_benchmark.fixture import BenchmarkFixture


def _make_schema(index: int, block_type: BlockType) -> BlockSchema:
    return BlockSchema(
        id=uuid.uuid4(),
        checksum=f"sha256:{index:08x}",
        fields={
            "title": f"Block{index}",
            "block_schema_references": {},
        },
        block_type_id=block_type.id,
        block_type=block_type,
        capabilities=[],
        version="1.0",
    )


def _build_rows(
    num_schemas: int,
) -> tuple[
    BlockSchema,
    list[tuple[BlockSchema, str | None, uuid.UUID | None]],
    dict[str, BlockSchema],
]:
    block_type = BlockType(id=uuid.uuid4(), name="BenchBlock", slug="bench-block")
    root = _make_schema(0, block_type)
    rows: list[tuple[BlockSchema, str | None, uuid.UUID | None]] = [(root, None, None)]
    for i in range(1, num_schemas + 1):
        child = _make_schema(i, block_type)
        rows.append((child, f"ref_{i}", root.id))

    checksum_index: dict[str, BlockSchema] = {}
    for bs, _, _ in rows:
        if bs.checksum is not None and bs.checksum not in checksum_index:
            checksum_index[bs.checksum] = bs

    return root, rows, checksum_index


@pytest.mark.parametrize("num_schemas", [10, 100, 1_000])
def bench_block_schema_checksum_lookup(
    benchmark: BenchmarkFixture, num_schemas: int
) -> None:
    _, rows, _ = _build_rows(num_schemas)

    def build_and_lookup() -> None:
        checksum_index: dict[str, BlockSchema] = {}
        for bs, _, _ in rows:
            if bs.checksum is not None and bs.checksum not in checksum_index:
                checksum_index[bs.checksum] = bs
        for bs, _, _ in rows:
            _find_block_schema_via_checksum(
                rows, bs.checksum, checksum_index=checksum_index
            )

    benchmark(build_and_lookup)


@pytest.mark.parametrize("num_schemas", [10, 50, 100])
def bench_construct_full_block_schema(
    benchmark: BenchmarkFixture, num_schemas: int
) -> None:
    root, rows, checksum_index = _build_rows(num_schemas)

    def reconstruct() -> BlockSchema | None:
        return _construct_full_block_schema(
            rows,
            root_block_schema=root,
            checksum_index=checksum_index,
        )

    result = benchmark(reconstruct)
    if result is None:
        raise RuntimeError("Expected reconstructed BlockSchema, got None")
    if len(result.fields["definitions"]) != num_schemas:
        raise RuntimeError(
            f"Expected {num_schemas} definitions, got {len(result.fields['definitions'])}"
        )
