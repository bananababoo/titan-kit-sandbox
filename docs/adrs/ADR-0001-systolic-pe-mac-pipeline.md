---
id: ADR-0001
title: Registered 16x16 systolic PE MAC pipeline
status: accepted
subsystem: Compute / PEs
milestone: TITAN-0 Q4 2027
source_pr: 12
rtl_author: alice-rtl
dv_issue: DV-0001
superseded_by: null
date: 2026-11-18
files:
  - blocks/compute/pe_mac.sv
  - verif/compute/test_pe_mac.py
---

# ADR-0001: Registered 16x16 systolic PE MAC pipeline

Linked context: [[Compute / PEs]], [[TITAN-0 Q4 2027]], [[pe_mac]], [[DV-0001]].

## Context
`pe_mac` forms the inner processing element of the 16x16 INT16 systolic array in the Compute / PEs subsystem for TITAN-0 Q4 2027. Each lane multiplies signed 16-bit activations and weights every cycle while streaming partial sums downstream.

## Decision and quantitative rationale
Implement a 2-stage registered pipeline with a 32-bit signed product register (`prod_q`) and a 40-bit signed accumulator (`acc_q`). Allocating 8 guard bits above the 32-bit product allows 256 consecutive MAC accumulations without two's-complement wraparound while meeting the 2.0 ns (500 MHz) clock period with 190 ps setup slack.

## Rejected alternatives
We rejected a single-cycle combinational multiply-accumulate datapath because the 40-bit carry-propagate adder in series with the 16x16 multiplier exceeded the 2.0 ns clock budget by 310 ps. We also ruled out truncating intermediate products to 24 bits due to >1.4 dB SQNR loss on attention projections.

## Corner cases and reset risks
Asynchronous active-low `rst_n` must clear `prod_q`, `acc_q`, `stage1_valid_q`, and `valid_out_q` within 1 cycle during active `valid_in` traffic. Simultaneous `clear_acc` and `valid_in` must load the new extended product rather than adding stale accumulator state, and alternating `ready_in` backpressure stalls must hold `pipe_advance` low with zero dropped or double-counted beats across 256-deep maximum negative (`-32768 * -32768`) bursts.
