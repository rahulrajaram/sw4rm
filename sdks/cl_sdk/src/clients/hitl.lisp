;;;; hitl.lisp - Human-in-the-Loop (HITL) Service client for SW4RM
;;;;
;;;; Handles escalation of decisions to human operators when agent confidence
;;;; is low, risks are high, or policy requires human approval.

(in-package :sw4rm-sdk)

;;;; Client Class

(defclass hitl-client (base-client)
  ()
  (:documentation "Client for the SW4RM Human-in-the-Loop (HITL) Service.

The HITL service provides:
- Decision escalation to human operators
- Invocation request management
- Human response capture and routing

Agents escalate to HITL when:
- Confidence scores are below threshold
- Risk levels exceed acceptable limits
- Policy explicitly requires human approval
- Ambiguous situations require human judgment

The service queues invocations for human review and routes responses
back to the requesting agents."))

;;;; RPC Methods

(defgeneric escalate (client invocation)
  (:documentation "Submit a HITL invocation for human decision.

Escalates a decision or action to a human operator for review and
approval. The invocation includes context, options, and metadata to
help the human make an informed decision.

Args:
  client: The hitl-client instance.
  invocation: HITL invocation plist with:
    :reason-type (integer) - HitlReasonType, for example +SECURITY-APPROVAL+
    :context (string or bytes) - Detailed context for the human reviewer
    :proposed-actions (list of strings) - Actions to choose from
    :priority (integer, optional) - Default 0
    :timeout-seconds (integer, optional) - How long to wait for the decision.
      Without it, the call waits for the timeout of the client: 30 seconds by
      default, which is short for a person.

Returns:
  Decision response plist with:
    :action (string) - The action that was chosen
    :decision-payload (bytes) - Additional data
    :rationale (string) - Explanation of the reviewer

Signals:
  RPC-ERROR: If escalation fails or times out.

Example:
  (escalate client
            (list :reason-type +security-approval+
                  :context \"About to delete production database table 'users'\"
                  :proposed-actions '(\"proceed\" \"cancel\")
                  :timeout-seconds 3600))"))

(defmethod escalate ((client hitl-client) invocation)
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-hitl-invocation invocation))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.hitl.HitlService/Decide"
                            request-bytes
                            :deadline-ms (let ((seconds (getf invocation :timeout-seconds)))
                                           (if seconds
                                               (* 1000 seconds)
                                               (client-timeout-ms client))))))
      (decode-hitl-decision response-bytes))))

(defgeneric respond (client decision-id selected-option &optional notes)
  (:documentation "Submit a human decision response.

Records a human operator's decision for a pending HITL invocation.
This is typically called by the HITL service UI or operator interface.

Args:
  client: The hitl-client instance.
  decision-id: Unique identifier of the pending decision.
  selected-option: Option ID selected by the human.
  notes: Optional notes or rationale from the human operator.

Returns:
  Response confirmation plist with :recorded boolean.

Signals:
  RPC-ERROR: If decision not found or response recording fails.

Example:
  (respond client \"decision-789\" \"cancel\"
           \"Too risky - need backup first\")"))

(defmethod respond ((client hitl-client) decision-id selected-option
                    &optional (notes ""))
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-hitl-response-request decision-id selected-option notes))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.hitl.HitlService/Respond"
                            request-bytes
                            :deadline-ms (client-timeout-ms client))))
      (decode-hitl-response-response response-bytes))))

(defgeneric get-pending (client &optional operator-id)
  (:documentation "Get pending HITL invocations awaiting human decision.

Retrieves all invocations that are waiting for human review, optionally
filtered by the assigned operator.

Args:
  client: The hitl-client instance.
  operator-id: Optional operator ID to filter by assigned invocations.

Returns:
  List of pending invocation plists, each with:
    :decision-id (string) - Decision identifier
    :correlation-id (string) - Associated workflow/task
    :reason-type (keyword) - Escalation reason
    :context (string) - Context for review
    :options (list) - Available decision options
    :created-at (timestamp) - Invocation creation time
    :timeout-at (timestamp, optional) - Invocation timeout

Signals:
  RPC-ERROR: If query fails.

Example:
  ;; Get all pending invocations
  (get-pending client)

  ;; Get pending invocations for specific operator
  (get-pending client \"operator-alice\")"))

(defmethod get-pending ((client hitl-client) &optional operator-id)
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-hitl-pending-request operator-id))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.hitl.HitlService/GetPending"
                            request-bytes
                            :deadline-ms (client-timeout-ms client))))
      (decode-hitl-pending-response response-bytes))))

(defgeneric get-decision-status (client decision-id)
  (:documentation "Get the status of a HITL decision.

Retrieves the current state of a decision, including whether it has
been decided and the selected option.

Args:
  client: The hitl-client instance.
  decision-id: Unique identifier of the decision.

Returns:
  Decision status plist with:
    :decision-id (string) - Decision identifier
    :status (keyword) - :pending, :decided, or :timed-out
    :selected-option (string, optional) - Option ID if decided
    :notes (string, optional) - Human notes if decided
    :decided-at (timestamp, optional) - Decision timestamp

Signals:
  RPC-ERROR: If decision not found or query fails.

Example:
  (get-decision-status client \"decision-789\")
  => (:decision-id \"decision-789\"
      :status :decided
      :selected-option \"cancel\"
      :notes \"Too risky - need backup first\")"))

(defmethod get-decision-status ((client hitl-client) decision-id)
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-hitl-decision-status-request decision-id))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.hitl.HitlService/GetDecisionStatus"
                            request-bytes
                            :deadline-ms (client-timeout-ms client))))
      (decode-hitl-decision-status-response response-bytes))))
