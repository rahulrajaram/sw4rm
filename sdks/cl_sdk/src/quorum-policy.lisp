;;;; quorum-policy.lisp — runtime-neutral SW4-001 quorum evaluation

(in-package #:sw4rm-sdk)

;;; Rules and outcomes are immutable value objects by convention.  Evaluation
;;; never mutates votes or policy, so callers can safely reuse them.

(defstruct (minimum-votes (:constructor %make-minimum-votes (n)))
  (n 0 :read-only t))
(defstruct (minimum-fraction (:constructor %make-minimum-fraction (fraction)))
  (fraction 0 :read-only t))
(defstruct (require-all (:constructor make-require-all (&optional (enabled t))))
  (enabled t :read-only t))

(defstruct (quorum-policy (:constructor %make-quorum-policy (rule on-failure)))
  (rule nil :read-only t)
  (on-failure nil :read-only t))

(defun make-minimum-votes (n)
  "Require at least N votes. N must be a non-negative integer."
  (unless (typep n '(integer 0))
    (error "Minimum votes must be a non-negative integer: ~S" n))
  (%make-minimum-votes n))

(defun %finite-non-negative-p (value)
  ;; Comparing a NaN can signal an arithmetic error instead of returning false.
  (and (realp value)
       (or (rationalp value)
           (ignore-errors (<= 0 value most-positive-long-float)))
       (>= value 0)))

(defun make-minimum-fraction (fraction)
  "Require FRACTION of the critics. FRACTION must be finite and non-negative."
  (unless (%finite-non-negative-p fraction)
    (error "Minimum fraction must be finite and non-negative: ~S" fraction))
  (%make-minimum-fraction fraction))

(defun make-quorum-policy (rule on-failure)
  "Combine a quorum RULE with the action to take when it is not met.
ON-FAILURE is :FAIL-CLOSED, :FAIL-WITH-ABSTAIN or :FAIL-WITH-AVAILABLE."
  (unless (typep rule '(or minimum-votes minimum-fraction require-all))
    (error "Unknown quorum rule: ~S" rule))
  (unless (member on-failure '(:fail-closed :fail-with-abstain :fail-with-available))
    (error "Unknown quorum failure action: ~S" on-failure))
  (%make-quorum-policy rule on-failure))

(defstruct (quorum-outcome (:constructor make-quorum-outcome
                              (met votes-received votes-expected threshold
                               &optional action all-votes)))
  met votes-received votes-expected threshold action all-votes)

(defun default-quorum-policy ()
  "Return the majority, fail-closed policy used by Python and Elixir."
  (make-quorum-policy (make-minimum-fraction 0.5d0) :fail-closed))

(defun %quorum-vote-critic-id (vote)
  (cond
    ((typep vote 'vote) (vote-agent-id vote))
    ((listp vote) (or (getf vote :critic-id) (getf vote :agent-id)))
    (t (error "Vote must be a VOTE struct or plist: ~S" vote))))

(defun %quorum-threshold (rule expected)
  (etypecase rule
    (minimum-votes (minimum-votes-n rule))
    (minimum-fraction (ceiling (* expected (minimum-fraction-fraction rule))))
    (require-all (if (require-all-enabled rule) expected 0))))

(defun %quorum-injected-votes (requested voted-ids)
  "Build zero-score abstain records for REQUESTED critics absent from VOTED-IDS."
  (loop for critic in requested
        unless (member critic voted-ids :test #'equal)
        collect (list :critic-id critic :score 0.0d0
                      :confidence 0.0d0 :passed nil :abstain t)))

(defun %quorum-action (failure votes injected)
  (ecase failure
    (:fail-closed
     (list :type :escalate-hitl
           :reason "Quorum not met — escalating to HITL"))
    (:fail-with-abstain
     (list :type :decided-with-abstains
           :injected-votes injected
           :all-votes (append votes injected)))
    (:fail-with-available
     (list :type :decided-with-available :all-votes votes))))

(defun evaluate-quorum (votes requested-critics policy)
  "Evaluate VOTES against REQUESTED-CRITICS and a QUORUM-POLICY.

The result mirrors the runtime-neutral Python contract: critic IDs count once
regardless of duplication in VOTES or in REQUESTED-CRITICS, also in the
expected count and among injected abstentions. Thresholds use CEILING, and
failure actions preserve the received votes for downstream aggregation.  On the not-met path, injected abstentions join ALL-VOTES so
cross-SDK aggregation sees the same cardinality."
  (let* ((voted-ids (remove-duplicates (mapcar #'%quorum-vote-critic-id votes)
                                      :test #'equal))
         (requested (remove-duplicates requested-critics
                                       :test #'equal :from-end t))
         (expected (length requested))
         (received (count-if (lambda (critic)
                               (member critic voted-ids :test #'equal))
                             requested))
         (threshold (%quorum-threshold (quorum-policy-rule policy) expected)))
    (if (>= received threshold)
        (make-quorum-outcome t received expected threshold nil votes)
        (let* ((injected
                 (when (eq (quorum-policy-on-failure policy) :fail-with-abstain)
                   (%quorum-injected-votes requested voted-ids)))
               (all-votes (append votes injected)))
          (make-quorum-outcome
           nil received expected threshold
           (%quorum-action (quorum-policy-on-failure policy)
                           votes injected)
           all-votes)))))
