# SW4RM charter

This page says what SW4RM is for, what it leaves to others, and who decides when
that changes. It is a guide for contributors, human or agent, and for reviewers.
The [specification](documentation/protocol/spec.md) defines the protocol; this page
does not add rules to it.

## Purpose

SW4RM is a coordination protocol, with SDKs, for agents that are built
independently. It gives them a common vocabulary for messages, handoffs, proposals,
review votes and decisions. Applications supply the agents and their work.

SW4RM is not a production platform on its own. It is a protocol with reference
implementations that people can use to build their own production systems.

## Principles

- **The protocol comes first.** `protos/` and the specification are the contract.
  SDKs and services follow them, not the reverse.
- **Report what happened, no more.** Accepted, delivered, handled and approved are
  separate facts. None of them is reported in place of another.
- **People keep the decision.** Missing answers and expired time are not approval,
  unless the operator chose that policy beforehand.
- **Say what is missing.** A gap between the specification and an implementation is
  documented. It is not hidden, and not settled by quietly changing either side.
- **SW4RM's own primitives come first.** Where SW4RM has a primitive, SDKs and services
  use it. A2A and other outside standards are tools at the edge: a gateway translates
  them to SW4RM, and they do not shape the protocol.
- **The languages agree.** The same call means the same thing in every SDK.

## Not goals

- Exactly-once side effects. Applications make their own effects safe to repeat.
- Distributed transactions or consensus across the reference services.
- Being a complete platform. Whoever builds a production system on SW4RM adds what it
  needs around the protocol, such as access control, operations and scaling.
- Deciding what agents do, which model they use, or how they reason.

## Who decides

Contributors fix bugs, and make the code do what the specification, the protos or the
documentation already say. That needs no permission.

The project owner ([@rahulrajaram](https://github.com/rahulrajaram)) decides:

- changes to message formats or to the rules in the specification;
- new public features, states or error codes that no SW4RM document calls for;
- which side changes when the specification and the implementation disagree and the
  text does not settle it;
- changes to this charter.

These start as a [proposal](CONTRIBUTING.md#protocol-change-process). Agreement between
an author and a reviewer does not replace the owner's decision, least of all when both
are agents.
