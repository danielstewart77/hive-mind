---
name: test-standards
description: |
  The test standards every automated test and every test review is held to — the Universal Testing Standard, the Unit, Integration and End-to-End standards, and the refute-requirements, refute-edges and refute-tests review standards. Trigger when planning tests, writing or changing a test, or reviewing a change's requirements, edges or tests. Other skills reference these documents by relative path; read the ones named before starting.
harness:
  claude:
    user-invocable: false
---

# Test standards

Read the documents that apply before planning, writing or reviewing a test. Do not work from memory or from any summary of them.

## Test creation

- [Universal Testing Standard](Universal%20Testing%20Standard.md) — applies to every automated test.
- [Unit Test Standard](Unit%20Test%20Standard.md)
- [Integration Test Standard](Integration%20Test%20Standard.md)
- [End-to-End Test Standard](End-to-End%20Test%20Standard.md)

Each class standard is applied alongside the Universal Testing Standard and defines the scope of the tests written under it.

## Review

- [Refute Requirements](Refute%20Requirements.md)
- [Refute Edges](Refute%20Edges.md)
- [Refute Tests](Refute%20Tests.md)

## Referencing from another skill

A skill installed beside this one reaches these documents at `../test-standards/<document>.md`. A mind whose skills reference them must also have this skill.
