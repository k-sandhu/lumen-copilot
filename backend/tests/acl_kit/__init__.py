"""Connector permission proofs for ADR-0019 and issue #454.

A subject supplies raw ACL fixtures, a source audience oracle, and executable
change-replay probes. The kit runs that subject through the shared sync and
read paths using production adapters with an offline database and transport.
See the connector guide for enrollment.
"""
