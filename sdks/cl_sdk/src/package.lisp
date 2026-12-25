;;;; package.lisp - Package definition for SW4RM SDK

(defpackage #:sw4rm-sdk
  (:use #:cl #:alexandria)
  (:documentation "SW4RM Protocol SDK for Common Lisp.

This package provides a full peer implementation of the SW4RM protocol for
interruptible, message-driven agent coordination.

The SDK implements:
- Message envelope construction with Three-ID model (message_id, correlation_id, idempotency_token)
- Comprehensive error condition hierarchy with restart support
- Agent lifecycle state machine (INITIALIZING -> RUNNABLE -> SCHEDULED -> RUNNING -> COMPLETED/FAILED)
- Activity buffer for tracking in-flight operations
- Idempotency tokens. Your code has to detect duplicates
- Worktree state management for isolated Git operations
- Negotiation protocol support for multi-agent coordination
- Policy-based access control and audit trails
- gRPC client infrastructure for all SW4RM services

See documentation/protocol/spec.md for the canonical protocol specification.")

  ;; Constants - All protocol enums and defaults
  (:export
   ;; MessageType enum
   #:+message-type-unspecified+
   #:+control+
   #:+data+
   #:+heartbeat+
   #:+notification+
   #:+acknowledgement+
   #:+hitl-invocation+
   #:+worktree-control+
   #:+negotiation+
   #:+tool-call+
   #:+tool-result+
   #:+tool-error+

   ;; AckStage enum
   #:+ack-stage-unspecified+
   #:+received+
   #:+read+
   #:+fulfilled+
   #:+rejected+
   #:+failed+
   #:+timed-out+

   ;; ErrorCode enum
   #:+error-code-unspecified+
   #:+buffer-full+
   #:+no-route+
   #:+ack-timeout+
   #:+agent-unavailable+
   #:+agent-shutdown+
   #:+validation-error+
   #:+permission-denied+
   #:+unsupported-message-type+
   #:+oversize-payload+
   #:+tool-timeout+
   #:+partial-delivery+
   #:+forced-preemption+
   #:+ttl-expired+
   #:+duplicate-detected+
   #:+already-in-progress+
   #:+overloaded+
   #:+redirect+
   #:+internal-error+

   ;; AgentState enum
   #:+agent-state-unspecified+
   #:+initializing+
   #:+runnable+
   #:+scheduled+
   #:+running+
   #:+waiting+
   #:+waiting-resources+
   #:+suspended+
   #:+resumed+
   #:+completed+
   #:+agent-failed+
   #:+shutting-down+
   #:+recovering+

   ;; CommunicationClass enum
   #:+communication-class-unspecified+
   #:+privileged+
   #:+standard+
   #:+bulk+

   ;; DebateIntensity enum
   #:+debate-intensity-unspecified+
   #:+lowest+
   #:+low+
   #:+medium+
   #:+high+
   #:+highest+

   ;; HitlReasonType enum
   #:+hitl-reason-unspecified+
   #:+conflict+
   #:+security-approval+
   #:+task-escalation+
   #:+manual-override+
   #:+worktree-override+
   #:+debate-deadlock+
   #:+tool-privilege-escalation+
   #:+connector-approval+

   ;; EnvelopeState enum
   #:+envelope-state-unspecified+
   #:+sent+
   #:+received-envelope+
   #:+read-envelope+
   #:+fulfilled-envelope+
   #:+rejected-envelope+
   #:+failed-envelope+
   #:+timed-out-envelope+

   ;; WorktreeState enum
   #:+worktree-state-unspecified+
   #:+unbound+
   #:+bound-home+
   #:+switch-pending+
   #:+bound-non-home+
   #:+bind-failed+

   ;; Default ports and addresses
   #:+default-router-port+
   #:+default-registry-port+
   #:+default-scheduler-port+
   #:+default-hitl-port+
   #:+default-worktree-port+
   #:+default-tool-port+
   #:+default-connector-port+
   #:+default-negotiation-port+
   #:+default-reasoning-port+
   #:+default-logging-port+
   #:*default-host*)

  ;; Errors - Condition hierarchy
  (:export
   #:sw4rm-error
   #:sw4rm-error-message
   #:sw4rm-error-error-code

   #:rpc-error
   #:rpc-error-status-code
   #:rpc-error-details

   #:validation-error
   #:validation-error-field
   #:validation-error-constraint

   #:state-transition-error
   #:state-transition-error-from-state
   #:state-transition-error-to-state
   #:state-transition-error-allowed-transitions

   #:timeout-error
   #:timeout-error-operation
   #:timeout-error-timeout-ms

   #:buffer-full-error
   #:buffer-full-error-current-size
   #:buffer-full-error-max-size

   #:negotiation-error
   #:negotiation-error-negotiation-id
   #:negotiation-error-phase

   #:worktree-error
   #:worktree-error-worktree-id
   #:worktree-error-state

   #:duplicate-detected-error
   #:duplicate-detected-error-idempotency-token

   ;; Error handling macros
   #:with-sw4rm-error-handling
   #:invoke-sw4rm-restart)

  ;; Config - Configuration structures
  (:export
   #:endpoints
   #:make-endpoints
   #:endpoints-router
   #:endpoints-registry
   #:endpoints-scheduler
   #:endpoints-hitl
   #:endpoints-worktree
   #:endpoints-tool
   #:endpoints-connector
   #:endpoints-negotiation
   #:endpoints-reasoning
   #:endpoints-logging

   #:agent-config
   #:make-agent-config
   #:agent-config-agent-id
   #:agent-config-name
   #:agent-config-description
   #:agent-config-version
   #:agent-config-capabilities
   #:agent-config-endpoints
   #:agent-config-timeout-ms
   #:agent-config-retry-max-attempts
   #:agent-config-heartbeat-interval-ms

   #:make-default-endpoints
   #:load-config-from-env)

  ;; Envelope - Message construction
  (:export
   #:make-envelope
   #:update-envelope-state
   #:terminal-state-p
   #:compute-idempotency-token
   #:compute-deterministic-hash
   #:make-idempotency-token
   #:generate-uuid

   #:sequence-tracker
   #:make-sequence-tracker
   #:next-sequence)

  ;; Negotiation events
  (:export
   #:make-event-emitter
   #:on
   #:off
   #:emit
   #:listener-count
   #:get-history
   #:clear-history
   #:clear-listeners
   #:negotiation-event
   #:negotiation-event-event-id
   #:negotiation-event-event-type
   #:negotiation-event-room-id
   #:negotiation-event-agent-id
   #:negotiation-event-timestamp
   #:negotiation-event-payload
   #:make-participant-joined-event
   #:make-participant-left-event
   #:make-proposal-submitted-event
   #:make-critique-added-event
   #:make-vote-cast-event
   #:make-round-complete-event
   #:make-approved-event
   #:make-rejected-event)

  ;; Voting
  (:export
   #:make-vote
   #:vote-agent-id
   #:vote-choice
   #:vote-confidence
   #:vote-timestamp
   #:vote-metadata
   #:vote-to-plist
   #:make-vote-from-plist
   #:aggregate
   #:strategy-name
   #:majority-vote-strategy
   #:confidence-weighted-strategy
   #:simple-average-strategy
   #:borda-count-strategy
   #:voting-aggregator
   #:run-vote
   #:set-strategy
   #:get-round-history
   #:voting-round
   #:voting-round-round-id
   #:voting-round-strategy-name
   #:voting-round-votes)

  ;; Runtime-neutral scored vote aggregation (score-summary-v1)
  (:export
   #:score-summary
   #:make-score-summary
   #:score-summary-mean
   #:score-summary-min-score
   #:score-summary-max-score
   #:score-summary-std-dev
   #:score-summary-weighted-mean
   #:score-summary-vote-count
   #:aggregate-votes)

  ;; Audit proofs and records
  (:export
   #:audit-proof
   #:make-audit-proof
   #:audit-proof-proof-id
   #:audit-proof-proof-type
   #:audit-proof-proof-data
   #:audit-proof-created-at
   #:audit-proof-verified
   #:audit-proof-actor-id
   #:audit-proof-action
   #:compute-envelope-hash
   #:create-simple-proof
   #:create-keyed-proof
   #:verify-audit-proof
   #:verify-keyed-proof
   #:create-proof
   #:verify-proof
   #:record-audit
   #:query-records
   #:create-audit-record
   #:in-memory-auditor
   #:no-op-auditor)

  ;; Persistence backends
  (:export
   #:persistence-error
   #:json-file-persistence
   #:in-memory-persistence
   #:make-json-file-persistence
   #:make-in-memory-persistence
   #:save-records
   #:load-records
   #:clear-records
   #:list-namespaces
   #:close-persistence)

  ;; Quorum policy (SW4-001), matching the runtime-neutral Python contract
  (:export
   #:minimum-votes
   #:make-minimum-votes
   #:minimum-votes-n
   #:minimum-fraction
   #:make-minimum-fraction
   #:minimum-fraction-fraction
   #:require-all
   #:make-require-all
   #:require-all-enabled
   #:quorum-policy
   #:make-quorum-policy
   #:quorum-policy-rule
   #:quorum-policy-on-failure
   #:default-quorum-policy
   #:quorum-outcome
   #:quorum-outcome-met
   #:quorum-outcome-votes-received
   #:quorum-outcome-votes-expected
   #:quorum-outcome-threshold
   #:quorum-outcome-action
   #:quorum-outcome-all-votes
   #:evaluate-quorum)

  ;; Secrets
  (:export
   #:make-file-backend
   #:make-env-backend
   #:make-default-resolver
   #:get-secret
   #:set-secret
   #:delete-secret
   #:list-secrets
   #:add-backend
   #:remove-backend
   #:resolve-secret
   #:store-secret
   #:secret-resolver
   #:secret-not-found
   #:secret-key
   #:secret-backend-error)

  ;; Gateway redirect emitter (SW4-005 local gateway helper)
  (:export
   #:+registration-type-standard-agent+
   #:+registration-type-swarm-gateway+
   #:+default-peer-liveness-threshold-ms+
   #:+non-serving-agent-states+
   #:gateway-peer-descriptor
   #:make-gateway-peer-descriptor
   #:gateway-peer-descriptor-agent-id
   #:gateway-peer-descriptor-registration-type
   #:gateway-peer-descriptor-capabilities
   #:gateway-redirect-emitter
   #:set-peer-descriptors
   #:update-peer-runtime-state
   #:touch-peer-heartbeat
   #:record-peer-overloaded
   #:emit-overloaded-response)

  ;; Transport — gRPC channel and call API
  (:export
   #:*grpc-available*
   #:grpc-channel
   #:make-grpc-channel
   #:destroy-grpc-channel
   #:grpc-unary-call
   #:grpc-server-stream
   #:stream-handle
   #:wait-for-stream
   #:stream-handle-error
   #:cancel-stream)

  ;; Codec — protobuf wire-format primitives (reusable by haake codecs)
  (:export
   #:encode-varint
   #:decode-varint
   #:encode-field-varint
   #:encode-field-string
   #:encode-field-bytes
   #:encode-field-submessage
   #:encode-field-bool
   #:encode-envelope
   #:decode-envelope
   #:stream-item-seq
   #:encode-delivery-ack-request
   #:decode-delivery-ack-response)

  ;; Router consumer delivery acknowledgements
  (:export
   #:router-client
   #:send-envelope
   #:open-stream
   #:ack-delivery
   #:close-stream)

  ;; Local tracking and tool calls, as the examples use them
  (:export
   #:make-ack-manager
   #:track-outgoing
   #:update-ack
   #:get-unacked
   #:ack-manager-get
   #:ack-record-stage
   #:terminal-ack-stage-p
   #:activity-buffer
   #:upsert-activity
   #:current-size
   #:is-full-p
   #:list-buffer-activities
   #:reconcile
   #:activity-entry-task-id
   #:activity-entry-branch
   #:connector-client
   #:register-provider
   #:tool-client
   #:call-tool
   #:stream-tool-call
   #:cancel-tool-call)

  (:export #:scheduler-client #:shutdown-agent #:workflow-client #:start-workflow)

  (:export #:protocol-client #:protocol-rpc-paths #:connect #:disconnect
           #:call-protocol-rpc #:stream-protocol-rpc
           #:encode-protocol-message #:decode-protocol-message)

  ;; Handoff client (SW4-004/SW4-005 local surface)
  (:export
   #:handoff-client
   #:+default-max-retries-on-overloaded+
   #:+default-initial-backoff-ms+
   #:+default-backoff-multiplier+
   #:+default-max-backoff-ms+
   #:+default-allow-spillover-routing+
   #:+default-max-redirects+
   #:delegate-to-swarm
   #:+min-cancel-grace-period-ms+
   #:handoff-default-delegation-policy
   #:initiate-handoff
   #:accept-handoff
   #:reject-handoff
   #:reject-handoff-with-options
   #:complete-handoff
   #:get-pending-handoffs
   #:get-handoff-status
   #:register-child-delegation
   #:cancel-delegation
   #:cancelled-delegation-p
   #:cancellation-grace-expired-p
   #:forced-preemption-error-code
   #:collect-forced-preemptions)

  ;; LLM Clients — conditions, base class, providers, factory
  (:export
   ;; Conditions
   #:llm-error
   #:llm-authentication-error
   #:llm-rate-limit-error
   #:llm-timeout-error
   #:llm-context-length-error

   ;; Response helpers
   #:make-llm-response
   #:llm-response-content
   #:llm-response-model
   #:llm-response-usage

   ;; Base class and generic function
   #:llm-client
   #:llm-client-default-model
   #:llm-client-api-key
   #:llm-query
   #:estimate-tokens
   #:load-key-from-file

   ;; Rate limiter
   #:token-bucket
   #:make-rate-limiter
   #:acquire
   #:record-rate-limit
   #:record-success
   #:bucket-tokens
   #:bucket-current-tpm
   #:bucket-base-tpm
   #:bucket-enabled-p
   #:bucket-adaptive-p
   #:*global-rate-limiter*
   #:get-global-rate-limiter
   #:reset-global-rate-limiter

   ;; Groq client
   #:groq-client
   #:make-groq-client
   #:+groq-default-model+
   #:+groq-api-url+

   ;; Anthropic client
   #:anthropic-client
   #:make-anthropic-client
   #:+anthropic-default-model+
   #:+anthropic-api-url+
   #:+anthropic-api-version+

   ;; Mock client
   #:mock-llm-client
   #:make-mock-llm-client
   #:mock-client-responses
   #:mock-client-call-count
   #:mock-client-call-history
   #:mock-client-reset

   ;; Factory
   #:create-llm-client))
