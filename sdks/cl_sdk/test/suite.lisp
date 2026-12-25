;;;; suite.lisp - FiveAM test suite for the SW4RM Common Lisp SDK
;;;;
;;;; Covers: constants parity, ack-manager lifecycle, control types,
;;;;         activity-buffer operations, and client stub error signaling.
;;;;
;;;; Run with:
;;;;   (ql:quickload :fiveam)
;;;;   (load "test/suite.lisp")
;;;;   (fiveam:run! 'sw4rm-test::sw4rm-suite)

;;; -----------------------------------------------------------------------
;;; Package
;;; -----------------------------------------------------------------------

(defpackage :sw4rm-test
  (:use :cl :fiveam :sw4rm-sdk)
  ;; Not public API
  (:import-from :sw4rm-sdk
                #:make-interceptor-chain #:add-interceptor #:process-request
                #:process-response #:make-logging-interceptor #:policy #:create-policy
                #:policy-name #:policy-rules #:get-policy #:set-policy #:delete-policy
                #:make-json-file-policy-store #:policy-store-error #:close-persistence
                #:*ambiguous-escapes*))

(in-package :sw4rm-test)

(def-suite sw4rm-suite :description "SW4RM CL SDK tests")
(in-suite sw4rm-suite)

(defmacro with-stubs (bindings &body body)
  "Run BODY with each (NAME FUNCTION) in BINDINGS replacing a global function."
  (let ((saved (loop for nil in bindings collect (gensym "SAVED"))))
    `(let ,(loop for (name) in bindings for variable in saved
                 collect `(,variable (symbol-function ',name)))
       (unwind-protect
            (progn
              ,@(loop for (name function) in bindings
                      collect `(setf (symbol-function ',name) ,function))
              ,@body)
         ,@(loop for (name) in bindings for variable in saved
                 collect `(setf (symbol-function ',name) ,variable))))))


;;; =======================================================================
;;;  1. Constants Parity
;;; =======================================================================
;;;
;;; Verify that the Lisp constants match the canonical protobuf enum values.
;;; Any drift here means the SDK is out of sync with the wire protocol.

(def-suite constants-suite :description "Protocol constant parity checks"
  :in sw4rm-suite)
(in-suite constants-suite)

;; -- MessageType enum (spec S11) ------------------------------------------

(test message-type-unspecified-is-0
  "MessageType UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+message-type-unspecified+)))

(test message-type-control-is-1
  "MessageType CONTROL must be 1."
  (is (= 1 sw4rm-sdk::+control+)))

(test message-type-data-is-2
  "MessageType DATA must be 2."
  (is (= 2 sw4rm-sdk::+data+)))

(test message-type-heartbeat-is-3
  "MessageType HEARTBEAT must be 3."
  (is (= 3 sw4rm-sdk::+heartbeat+)))

(test message-type-notification-is-4
  "MessageType NOTIFICATION must be 4."
  (is (= 4 sw4rm-sdk::+notification+)))

(test message-type-acknowledgement-is-5
  "MessageType ACKNOWLEDGEMENT must be 5."
  (is (= 5 sw4rm-sdk::+acknowledgement+)))

(test message-type-hitl-invocation-is-6
  "MessageType HITL_INVOCATION must be 6."
  (is (= 6 sw4rm-sdk::+hitl-invocation+)))

(test message-type-worktree-control-is-7
  "MessageType WORKTREE_CONTROL must be 7."
  (is (= 7 sw4rm-sdk::+worktree-control+)))

(test message-type-negotiation-is-8
  "MessageType NEGOTIATION must be 8."
  (is (= 8 sw4rm-sdk::+negotiation+)))

(test message-type-tool-call-is-9
  "MessageType TOOL_CALL must be 9."
  (is (= 9 sw4rm-sdk::+tool-call+)))

(test message-type-tool-result-is-10
  "MessageType TOOL_RESULT must be 10."
  (is (= 10 sw4rm-sdk::+tool-result+)))

(test message-type-tool-error-is-11
  "MessageType TOOL_ERROR must be 11."
  (is (= 11 sw4rm-sdk::+tool-error+)))

;; -- AckStage enum (spec S11) ---------------------------------------------

(test ack-stage-unspecified-is-0
  "AckStage UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+ack-stage-unspecified+)))

(test ack-stage-received-is-1
  "AckStage RECEIVED must be 1."
  (is (= 1 sw4rm-sdk::+received+)))

(test ack-stage-read-is-2
  "AckStage READ must be 2."
  (is (= 2 sw4rm-sdk::+read+)))

(test ack-stage-fulfilled-is-3
  "AckStage FULFILLED must be 3."
  (is (= 3 sw4rm-sdk::+fulfilled+)))

(test ack-stage-rejected-is-4
  "AckStage REJECTED must be 4."
  (is (= 4 sw4rm-sdk::+rejected+)))

(test ack-stage-failed-is-5
  "AckStage FAILED must be 5."
  (is (= 5 sw4rm-sdk::+failed+)))

(test ack-stage-timed-out-is-6
  "AckStage TIMED_OUT must be 6."
  (is (= 6 sw4rm-sdk::+timed-out+)))

;; -- ErrorCode enum (spec S11) --------------------------------------------

(test error-code-unspecified-is-0
  "ErrorCode UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+error-code-unspecified+)))

(test error-code-buffer-full-is-1
  "ErrorCode BUFFER_FULL must be 1."
  (is (= 1 sw4rm-sdk::+buffer-full+)))

(test error-code-no-route-is-2
  "ErrorCode NO_ROUTE must be 2."
  (is (= 2 sw4rm-sdk::+no-route+)))

(test error-code-ack-timeout-is-3
  "ErrorCode ACK_TIMEOUT must be 3."
  (is (= 3 sw4rm-sdk::+ack-timeout+)))

(test error-code-internal-is-99
  "ErrorCode INTERNAL_ERROR must be 99."
  (is (= 99 sw4rm-sdk::+internal-error+)))

(test error-code-validation-is-6
  "ErrorCode VALIDATION_ERROR must be 6."
  (is (= 6 sw4rm-sdk::+validation-error+)))

(test error-code-permission-denied-is-7
  "ErrorCode PERMISSION_DENIED must be 7."
  (is (= 7 sw4rm-sdk::+permission-denied+)))

(test error-code-ttl-expired-is-13
  "ErrorCode TTL_EXPIRED must be 13."
  (is (= 13 sw4rm-sdk::+ttl-expired+)))

(test error-code-duplicate-detected-is-14
  "ErrorCode DUPLICATE_DETECTED must be 14."
  (is (= 14 sw4rm-sdk::+duplicate-detected+)))

(test error-code-already-in-progress-is-15
  "ErrorCode ALREADY_IN_PROGRESS must be 15."
  (is (= 15 sw4rm-sdk::+already-in-progress+)))

(test error-code-overloaded-is-16
  "ErrorCode OVERLOADED must be 16."
  (is (= 16 sw4rm-sdk::+overloaded+)))

(test error-code-redirect-is-20
  "ErrorCode REDIRECT must be 20."
  (is (= 20 sw4rm-sdk::+redirect+)))

;; -- AgentState enum (spec S8) --------------------------------------------

(test agent-state-unspecified-is-0
  "AgentState UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+agent-state-unspecified+)))

(test agent-state-initializing-is-1
  "AgentState INITIALIZING must be 1."
  (is (= 1 sw4rm-sdk::+initializing+)))

(test agent-state-runnable-is-2
  "AgentState RUNNABLE must be 2."
  (is (= 2 sw4rm-sdk::+runnable+)))

(test agent-state-scheduled-is-3
  "AgentState SCHEDULED must be 3."
  (is (= 3 sw4rm-sdk::+scheduled+)))

(test agent-state-running-is-4
  "AgentState RUNNING must be 4."
  (is (= 4 sw4rm-sdk::+running+)))

(test agent-state-waiting-is-5
  "AgentState WAITING must be 5."
  (is (= 5 sw4rm-sdk::+waiting+)))

(test agent-state-completed-is-9
  "AgentState COMPLETED must be 9."
  (is (= 9 sw4rm-sdk::+completed+)))

(test agent-state-shutting-down-is-11
  "AgentState SHUTTING_DOWN must be 11."
  (is (= 11 sw4rm-sdk::+shutting-down+)))

(test agent-state-recovering-is-12
  "AgentState RECOVERING must be 12."
  (is (= 12 sw4rm-sdk::+recovering+)))

;; -- WorktreeState enum (spec S16) ----------------------------------------

(test worktree-state-unspecified-is-0
  "WorktreeState UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+worktree-state-unspecified+)))

(test worktree-state-unbound-is-1
  "WorktreeState UNBOUND must be 1."
  (is (= 1 sw4rm-sdk::+unbound+)))

(test worktree-state-bound-home-is-2
  "WorktreeState BOUND_HOME must be 2."
  (is (= 2 sw4rm-sdk::+bound-home+)))

(test worktree-state-switch-pending-is-3
  "WorktreeState SWITCH_PENDING must be 3."
  (is (= 3 sw4rm-sdk::+switch-pending+)))

(test worktree-state-bound-non-home-is-4
  "WorktreeState BOUND_NON_HOME must be 4."
  (is (= 4 sw4rm-sdk::+bound-non-home+)))

(test worktree-state-bind-failed-is-5
  "WorktreeState BIND_FAILED must be 5."
  (is (= 5 sw4rm-sdk::+bind-failed+)))

;; -- CommunicationClass enum (spec S7.3) ----------------------------------

(test communication-class-unspecified-is-0
  "CommunicationClass UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+communication-class-unspecified+)))

(test communication-class-privileged-is-1
  "CommunicationClass PRIVILEGED must be 1."
  (is (= 1 sw4rm-sdk::+privileged+)))

(test communication-class-standard-is-2
  "CommunicationClass STANDARD must be 2."
  (is (= 2 sw4rm-sdk::+standard+)))

(test communication-class-bulk-is-3
  "CommunicationClass BULK must be 3."
  (is (= 3 sw4rm-sdk::+bulk+)))

;; -- EnvelopeState enum (spec S11) ----------------------------------------

(test envelope-state-unspecified-is-0
  "EnvelopeState UNSPECIFIED must be 0."
  (is (= 0 sw4rm-sdk::+envelope-state-unspecified+)))

(test envelope-state-sent-is-1
  "EnvelopeState SENT must be 1."
  (is (= 1 sw4rm-sdk::+sent+)))

(test envelope-state-received-is-2
  "EnvelopeState RECEIVED must be 2."
  (is (= 2 sw4rm-sdk::+received-envelope+)))

(test envelope-state-fulfilled-is-4
  "EnvelopeState FULFILLED must be 4."
  (is (= 4 sw4rm-sdk::+fulfilled-envelope+)))

(test envelope-state-timed-out-is-7
  "EnvelopeState TIMED_OUT must be 7."
  (is (= 7 sw4rm-sdk::+timed-out-envelope+)))

;; -- Default ports (spec S5) ----------------------------------------------

(test default-router-port
  "Default router port must be 50051."
  (is (= 50051 sw4rm-sdk::+default-router-port+)))

(test default-registry-port
  "Default registry port must be 50052."
  (is (= 50052 sw4rm-sdk::+default-registry-port+)))

(test default-scheduler-port
  "Default scheduler port must be 50053."
  (is (= 50053 sw4rm-sdk::+default-scheduler-port+)))

(test default-hitl-port
  "Default HITL port must be 50054."
  (is (= 50054 sw4rm-sdk::+default-hitl-port+)))

;; -- Default parameters ---------------------------------------------------

(test default-timeout-ms
  "Default timeout must be 30000 ms."
  (is (= 30000 sw4rm-sdk::*default-timeout-ms*)))

(test default-ack-timeout-ms
  "Default ACK timeout must be 10000 ms (per spec S11)."
  (is (= 10000 sw4rm-sdk::*default-ack-timeout-ms*)))

(test default-heartbeat-interval-ms
  "Default heartbeat interval must be 30000 ms."
  (is (= 30000 sw4rm-sdk::*default-heartbeat-interval-ms*)))

(test default-activity-buffer-size
  "Default activity buffer size must be 10000 (per spec S10.1)."
  (is (= 10000 sw4rm-sdk::*default-activity-buffer-size*)))

(test default-deduplication-window
  "Default deduplication window must be 3600 seconds (per spec S11.2)."
  (is (= 3600 sw4rm-sdk::*default-deduplication-window-seconds*)))

;;; =======================================================================
;;;  1b. Quorum Policy (SW4-001)
;;; =======================================================================

(def-suite quorum-policy-suite :description "Quorum policy parity tests"
  :in sw4rm-suite)
(in-suite quorum-policy-suite)

(test quorum-default-is-majority-fail-closed
  "The default policy matches the Python/Elixir runtime-neutral contract."
  (let ((policy (sw4rm-sdk:default-quorum-policy)))
    (is (typep (sw4rm-sdk:quorum-policy-rule policy)
               'sw4rm-sdk:minimum-fraction))
    (is (= 0.5d0 (sw4rm-sdk:minimum-fraction-fraction
                  (sw4rm-sdk:quorum-policy-rule policy))))
    (is (eq :fail-closed (sw4rm-sdk:quorum-policy-on-failure policy)))))

(test quorum-fraction-ceils-and-filters-critics
  "Thresholds ceil and votes from unrequested critics do not count."
  (let* ((policy (sw4rm-sdk:make-quorum-policy
                  (sw4rm-sdk:make-minimum-fraction 0.5d0) :fail-closed))
         (outcome (sw4rm-sdk:evaluate-quorum
                   '((:critic-id "c1") (:critic-id "outside"))
                   '("c1" "c2" "c3") policy)))
    (is (not (sw4rm-sdk:quorum-outcome-met outcome)))
    (is (= 1 (sw4rm-sdk:quorum-outcome-votes-received outcome)))
    (is (= 2 (sw4rm-sdk:quorum-outcome-threshold outcome)))))

(test quorum-abstain-action-injects-missing
  "Fail-with-abstain supplies zero-score abstain records."
  (let* ((policy (sw4rm-sdk:make-quorum-policy
                  (sw4rm-sdk:make-minimum-votes 3) :fail-with-abstain))
         (outcome (sw4rm-sdk:evaluate-quorum
                   '((:critic-id "c1")) '("c1" "c2" "c3") policy))
         (action (sw4rm-sdk:quorum-outcome-action outcome))
         (injected (getf action :injected-votes)))
    (is (eq :decided-with-abstains (getf action :type)))
    (is (= 2 (length injected)))
    (is (every (lambda (vote) (getf vote :abstain)) injected))
    (is (= 3 (length (getf action :all-votes))))))

(test quorum-shared-vectors
  "The Lisp quorum evaluator matches quorum_vectors.json."
  (let* ((path (merge-pathnames
                #P"../../tests/conformance_vectors/quorum_vectors.json"
                (asdf:system-source-directory :sw4rm-sdk)))
         (data (with-open-file (stream path :direction :input)
                 (json:decode-json stream)))
         (vectors (%json-array->list (%json-object-get data "vectors"))))
    (dolist (vector vectors)
      (let* ((requested (%json-array->list (%json-object-get vector "requested")))
             (votes (mapcar (lambda (vote)
                              (list :critic-id (%json-object-get vote "critic_id")))
                            (%json-array->list (%json-object-get vector "votes"))))
             (rule-data (%json-object-get vector "rule"))
             (rule-kind (%json-object-get rule-data "kind"))
             (rule-value (%json-object-get rule-data "value"))
             (rule (cond
                     ((string= rule-kind "minimum_votes")
                      (sw4rm-sdk:make-minimum-votes rule-value))
                     ((string= rule-kind "minimum_fraction")
                      (sw4rm-sdk:make-minimum-fraction rule-value))
                     ((string= rule-kind "require_all")
                      (sw4rm-sdk:make-require-all rule-value))))
             (failure (intern (string-upcase
                               (substitute #\- #\_ (%json-object-get vector "on_failure")))
                              :keyword))
             (result (sw4rm-sdk:evaluate-quorum
                      votes requested (sw4rm-sdk:make-quorum-policy rule failure)))
             (expected (%json-object-get vector "expected"))
             (action (sw4rm-sdk:quorum-outcome-action result)))
        (is (eql (not (null (%json-object-get expected "met")))
                 (sw4rm-sdk:quorum-outcome-met result)))
        (is (= (%json-object-get expected "received")
               (sw4rm-sdk:quorum-outcome-votes-received result)))
        (is (= (%json-object-get expected "threshold")
               (sw4rm-sdk:quorum-outcome-threshold result)))
        (is (= (%json-object-get expected "all_vote_count")
               (length (sw4rm-sdk:quorum-outcome-all-votes result))))
        (is (= (%json-object-get expected "expected")
               (sw4rm-sdk:quorum-outcome-votes-expected result)))
        (is (string= (%json-object-get expected "action")
                     (if action
                         (string-downcase
                          (substitute #\_ #\- (symbol-name (getf action :type))))
                         "none")))
        (is (equal (%json-array->list (%json-object-get expected "injected"))
                   (mapcar (lambda (vote) (getf vote :critic-id))
                           (getf action :injected-votes))))))))

(test quorum-rules-reject-invalid-values
  "A bad rule or failure action is refused when it is built."
  (dolist (n '(-1 1.5 2.0 nil "2"))
    (signals error (sw4rm-sdk:make-minimum-votes n)))
  (dolist (fraction '(-0.1 -1 nil "0.5" #c(1 1)))
    (signals error (sw4rm-sdk:make-minimum-fraction fraction)))
  (signals error (sw4rm-sdk:make-minimum-fraction
                  (sw4rm-sdk::%u64-to-double-float #x7ff0000000000000)))
  (signals error (sw4rm-sdk:make-minimum-fraction
                  (sw4rm-sdk::%u64-to-double-float #x7ff8000000000000)))
  (dolist (fraction '(0 1/2 0.5 1.5d0))
    (is (= fraction (sw4rm-sdk:minimum-fraction-fraction
                     (sw4rm-sdk:make-minimum-fraction fraction)))))
  (signals error (sw4rm-sdk:make-quorum-policy (sw4rm-sdk:make-minimum-votes 0)
                                               :fail-closed-typo))
  (signals error (sw4rm-sdk:make-quorum-policy 2 :fail-closed)))

;;; =======================================================================
;;;  1d. Score aggregation vectors
;;; =======================================================================

(def-suite score-aggregation-suite :description "Score summary parity tests"
  :in sw4rm-suite)
(in-suite score-aggregation-suite)

(test score-aggregation-shared-vectors
  "The Lisp score summary matches score_aggregation_vectors.json."
  (let* ((path (merge-pathnames
                #P"../../tests/conformance_vectors/score_aggregation_vectors.json"
                (asdf:system-source-directory :sw4rm-sdk)))
         (data (with-open-file (stream path :direction :input)
                 (json:decode-json stream)))
         (vectors (%json-array->list (%json-object-get data "vectors"))))
    (dolist (vector vectors)
      (let ((id (%json-object-get vector "id")))
        (if (string= id "empty-input")
            (signals error (sw4rm-sdk:aggregate-votes nil))
            (let* ((raw-votes (%json-array->list (%json-object-get vector "votes")))
                   (votes (mapcar (lambda (vote)
                                    (list :score (%json-object-get vote "score")
                                          :confidence (%json-object-get vote "confidence")))
                                  raw-votes))
                   (expected (%json-object-get vector "expected"))
                   (summary (sw4rm-sdk:aggregate-votes votes)))
              (is (< (abs (- (sw4rm-sdk:score-summary-mean summary)
                             (%json-object-get expected "mean"))) 0.000001))
              (is (< (abs (- (sw4rm-sdk:score-summary-weighted-mean summary)
                             (%json-object-get expected "weighted_mean"))) 0.000001))
              (is (= (sw4rm-sdk:score-summary-min-score summary)
                     (%json-object-get expected "min_score")))
              (is (= (sw4rm-sdk:score-summary-max-score summary)
                     (%json-object-get expected "max_score")))
              (is (< (abs (- (sw4rm-sdk:score-summary-std-dev summary)
                             (%json-object-get expected "std_dev"))) 0.000001))
              (is (= (sw4rm-sdk:score-summary-vote-count summary)
                     (%json-object-get expected "vote_count")))))))))

;;; =======================================================================
;;;  1c. File persistence durability
;;; =======================================================================

(def-suite persistence-suite :description "Persistence durability tests"
  :in sw4rm-suite)
(in-suite persistence-suite)

(test persistence-atomic-roundtrip
  "A saved snapshot round-trips and does not leave its temporary sibling."
  (let* ((dir (merge-pathnames
               (format nil "sw4rm-cl-test-~D/" (random 1000000))
               (uiop:temporary-directory)))
         (backend (sw4rm-sdk:make-json-file-persistence dir))
         (path (merge-pathnames "default.json" dir)))
    (unwind-protect
         (progn
           (is (= 1 (sw4rm-sdk:save-records backend '((:id 1)))))
           (is (= 1 (length (sw4rm-sdk:load-records backend))))
           (is (probe-file path))
           (is (= 1 (length (%data-files dir)))))
      (uiop:delete-directory-tree dir :validate t :if-does-not-exist :ignore))))

(defun %call-with-state-directory (function)
  (let ((directory (uiop:ensure-directory-pathname
                    (merge-pathnames (format nil "sw4rm-state-~36R"
                                             (random (expt 36 12) (make-random-state t)))
                                     (uiop:temporary-directory)))))
    (ensure-directories-exist directory)
    (unwind-protect (funcall function directory)
      (sw4rm-sdk::%disown-state-files directory)
      (uiop:delete-directory-tree directory :validate t))))

(defmacro with-state-directory ((directory) &body body)
  "Run BODY with DIRECTORY naming a new directory that is deleted afterwards."
  `(%call-with-state-directory (lambda (,directory) ,@body)))

(defun %write-text (path text)
  (with-open-file (stream path :direction :output :if-exists :supersede
                               :external-format :utf-8)
    (write-string text stream))
  path)

(defun %data-files (directory)
  "Return the files in DIRECTORY that are not lock files."
  (remove "lock" (uiop:directory-files directory) :key #'pathname-type :test #'equal))

#+sbcl
(test persistence-save-keeps-permissions
  "Replacing a file keeps its mode, also while the new content is written."
  (with-state-directory (dir)
    (let ((path (%write-text (merge-pathnames "records.json" dir) "[]"))
          (sync #'sw4rm-sdk::%sync-output-stream))
      (dolist (mode '(#o600 #o640 #o664))
        (sb-posix:chmod (namestring path) mode)
        (let ((modes nil))
          (with-stubs ((sw4rm-sdk::%sync-output-stream
                        (lambda (stream)
                          (setf modes (mapcar #'%secret-file-mode
                                              (remove path (%data-files dir) :test #'equalp)))
                          (funcall sync stream))))
            (sw4rm-sdk::%atomic-json-write path '("x")))
          (is (equal (list mode) modes))
          (is (= mode (%secret-file-mode path))))))))

#+sbcl
(test new-state-files-are-private
  "Records and policies can hold payloads. A new file is 0600 whatever the umask."
  (with-state-directory (dir)
    (let ((umask (sb-posix:umask #o022)))
      (unwind-protect
           (let ((policies (merge-pathnames "policies.json" dir)))
             (save-records (make-json-file-persistence dir) '((:id 1)))
             (set-policy (make-json-file-policy-store policies) (create-policy :policy-id "a"))
             (dolist (path (uiop:directory-files dir))
               (is (= #o600 (%secret-file-mode path)) "~A" path)))
        (sb-posix:umask umask)))))

(defclass %failing-record () ())

(defmethod json:encode-json ((record %failing-record) &optional stream)
  (declare (ignore stream))
  (error "stop"))

(test persistence-writers-do-not-share-a-temporary-file
  "A second writer that runs in the middle of a write must not damage it."
  (with-state-directory (dir)
    (let* ((outer (make-json-file-persistence dir))
           (inner (make-json-file-persistence dir))
           (records (list (make-string 20000 :initial-element #\x) "last"))
           (sync #'sw4rm-sdk::%sync-output-stream)
           (seen-by-inner nil))
      (with-stubs ((sw4rm-sdk::%sync-output-stream
                    (lambda (stream)
                      (unless seen-by-inner
                        (setf seen-by-inner t)
                        (save-records inner '("inner"))
                        (setf seen-by-inner (load-records inner)))
                      (funcall sync stream))))
        (save-records outer records))
      (is (equal '("inner") seen-by-inner))
      (is (equal records (load-records outer)))
      ;; A failed write keeps the old file and leaves nothing behind.
      (signals persistence-error
        (save-records outer (list (make-instance '%failing-record))))
      (is (equal records (load-records outer)))
      (is (= 1 (length (%data-files dir)))))))

(defparameter *odd-text*
  (format nil "~C~C2 e~Cf 5~Cd~%\"\\u1f600\" ~C5 tab~C"
          (code-char #x1F600) (code-char #x10FFFD) (code-char #x301)
          (code-char #x2019) (code-char #x4E2D) #\Tab)
  "Emoji, combining character, newline, and hex digits after other characters.")

(test every-state-file-keeps-every-character
  (with-state-directory (dir)
    (let ((records (make-json-file-persistence dir))
          (secrets (merge-pathnames "secrets.json" dir))
          (policies (merge-pathnames "policies.json" dir)))
      (save-records records (list (list :text *odd-text* :list (list *odd-text* 1))))
      (is (equal `((:text . ,*odd-text*) (:list ,*odd-text* 1))
                 (first (load-records records))))
      (set-secret (make-file-backend secrets) *odd-text* *odd-text*)
      (is (string= *odd-text* (get-secret (make-file-backend secrets) *odd-text*)))
      (set-policy (make-json-file-policy-store policies)
                  (create-policy :policy-id *odd-text* :name *odd-text*
                                 :rules (list *odd-text*)))
      (let ((policy (get-policy (make-json-file-policy-store policies) *odd-text*)))
        (is (string= *odd-text* (policy-name policy)))
        (is (equal (list *odd-text*) (policy-rules policy))))
      ;; Every JSON reader must see the same text, so check the bytes as well.
      (is (search "\\ud83d\\ude00\\udbff\\udffd\\u0032 e\\u0301\\u0066"
                  (string-downcase (uiop:read-file-string secrets)))))))

(test text-that-0.6.0-damaged-is-never-altered-silently
  "0.6.0 wrote U+1F600 as \\u1f600, which JSON reads as U+1F60 and a zero."
  (with-state-directory (dir)
    (let* ((text "[{\"key\":\"k\",\"value\":\"\\u1f600\"}]")
           (path (%write-text (merge-pathnames "s.json" dir) text)))
      (signals secret-backend-error (make-file-backend path))
      (is (string= text (uiop:read-file-string path)))
      (let ((*ambiguous-escapes* :supplementary))
        (signals warning (make-file-backend path))
        (is (string= (string (code-char #x1F600))
                     (get-secret (handler-bind ((warning #'muffle-warning))
                                   (make-file-backend path))
                                 "k"))))
      (let ((*ambiguous-escapes* :standard))
        (is (string= (format nil "~C0" (code-char #x1F60))
                     (get-secret (make-file-backend path) "k")))))
    ;; Only one reading is possible: a CJK character before a digit, U+1F7E0.
    (let ((path (%write-text (merge-pathnames "t.json" dir)
                             "[{\"key\":\"k\",\"value\":\"\\u4e2d5 \\u1f7e0\"}]")))
      (is (string= (format nil "~C5 ~C" (code-char #x4E2D) (code-char #x1F7E0))
                   (get-secret (handler-bind ((warning #'muffle-warning))
                                 (make-file-backend path))
                               "k"))))))

(test damaged-records-file-is-reported-and-left-alone
  (dolist (damaged '("" "   " "[{\"id\":1" "{\"id\":1}" "\"text\"" "5" "[] trailing"
                     "nonsense"))
    (with-state-directory (dir)
      (let ((path (%write-text (merge-pathnames "default.json" dir) damaged))
            (backend (make-json-file-persistence dir)))
        (signals persistence-error (load-records backend))
        (signals persistence-error (clear-records backend))
        (is (string= damaged (uiop:read-file-string path)))))))

(test files-of-0.6.0-load
  "0.6.0 wrote a plist record as a flat list, and an empty list as null."
  (with-state-directory (dir)
    (let ((backend (make-json-file-persistence dir)))
      (%write-text (merge-pathnames "a.json" dir) "[[\"id\",1],{\"userName\":\"x\"}]")
      (%write-text (merge-pathnames "b.json" dir) "null")
      (%write-text (merge-pathnames "my notes.json" dir) "[1]")
      (is (equal '(("id" 1) ((:user-name . "x"))) (load-records backend :namespace "a")))
      (is (null (load-records backend :namespace "b")))
      (is (equal '(1) (load-records backend :namespace "my notes"))))))

(defun %native-path (name directory)
  "Return the path of the file NAME, taken literally, in DIRECTORY."
  (uiop:parse-native-namestring
   (concatenate 'string (uiop:native-namestring directory) name)))

(test two-namespaces-never-use-one-file
  (flet ((refused (backend name file owner)
           (dolist (use (list (lambda () (load-records backend :namespace name))
                              (lambda () (save-records backend '(9) :namespace name))
                              (lambda () (clear-records backend :namespace name))))
             (let ((text (handler-case (progn (funcall use) "no error")
                           (persistence-error (e) (princ-to-string e)))))
               (dolist (part (list file (prin1-to-string name) (prin1-to-string owner)))
                 (is (search part text) "~A is not in: ~A" part text))))))
    ;; Two namespaces of this version.
    (with-state-directory (dir)
      (let ((backend (make-json-file-persistence dir)))
        (save-records backend '(1) :namespace "a/b")
        (refused backend "a%2Fb" "a%2Fb.json" "a/b")
        (is (equal '(1) (load-records backend :namespace "a/b")))
        ;; What the error says makes room for both.
        (%write-text (%native-path "a%252Fb.json" dir) "[]")
        (save-records backend '(2) :namespace "a%2Fb")
        (is (equal '(1) (load-records backend :namespace "a/b")))
        (is (equal '(2) (load-records backend :namespace "a%2Fb")))
        (is (equal '("a%2Fb" "a/b") (sort (list-namespaces backend) #'string<)))))
    ;; Another spelling of the same path.
    (with-state-directory (dir)
      (let ((backend (make-json-file-persistence dir)))
        (save-records backend '(1) :namespace "a")
        (refused backend "./a" "a.json" "a")))
    ;; A file of 0.6.0.
    (with-state-directory (dir)
      (let ((backend (make-json-file-persistence dir))
            (old (%write-text (%native-path "a%2Fb.json" dir) "[1]")))
        (refused backend "a%2Fb" "a%252Fb.json" "a/b")
        (is (string= "[1]" (uiop:read-file-string old)))
        (rename-file old (%native-path "a%252Fb.json" dir))
        (is (equal '(1) (load-records backend :namespace "a%2Fb")))
        (is (null (load-records backend :namespace "a/b")))
        (is (equal '("a%2Fb") (list-namespaces backend)))))
    ;; Other files of 0.6.0 stay in use.
    (with-state-directory (dir)
      (let ((backend (make-json-file-persistence dir))
            (nested (merge-pathnames "a/b.json" dir)))
        (ensure-directories-exist nested)
        (%write-text nested "[1]")
        (%write-text (%native-path "50%.json" dir) "[3]")
        (is (equal '(1) (load-records backend :namespace "a/b")))
        (save-records backend '(2) :namespace "a/b")
        (is (string= "[2]" (uiop:read-file-string nested)))
        (is (equal '(3) (load-records backend :namespace "50%")))))))

(test unknown-fields-are-refused-not-dropped
  "Saving would otherwise lose what a newer version stored."
  (with-state-directory (dir)
    (let ((secrets (%write-text (merge-pathnames "s.json" dir)
                                "[{\"key\":\"k\",\"value\":\"v\",\"expires\":1}]"))
          (policies (%write-text (merge-pathnames "p.json" dir)
                                 "[{\"policyId\":\"a\",\"scope\":\"x\"}]")))
      (signals secret-backend-error (make-file-backend secrets))
      (signals policy-store-error (make-json-file-policy-store policies)))))

(test namespaces-stay-in-the-base-directory
  (with-state-directory (parent)
    (let* ((dir (merge-pathnames "store/" parent))
           (backend (make-json-file-persistence dir))
           (names (list "../escape" "/tmp/sw4rm-escape" "a/b" "a b" "A" "a" "*" ".." "~/x"
                        "caf\\e" (string (code-char #x1F600)))))
      (loop for name in names for index from 0
            do (save-records backend (list index) :namespace name))
      (loop for name in names for index from 0
            do (is (equal (list index) (load-records backend :namespace name)) "~A" name))
      (is (equal (sort (copy-list names) #'string<)
                 (sort (list-namespaces backend) #'string<)))
      (is (null (uiop:directory-files parent)))
      (is (= (length names) (length (%data-files dir))))
      (dolist (bad (list "" (string (code-char 0)) (make-string 300 :initial-element #\a)))
        (signals validation-error (save-records backend nil :namespace bad))))))

#+sbcl
(defun %run-lisp (&rest forms)
  "Run FORMS in a new Lisp process that has the SDK. Return its output and exit code."
  (multiple-value-bind (output errors code)
      (uiop:run-program
   (append (list sb-ext:*runtime-pathname* "--noinform" "--non-interactive" "--no-userinit"
                 "--eval" "(require :asdf)"
                 "--eval" (format nil "(setf asdf:*central-registry* '~S)"
                                  (remove nil (mapcar #'asdf:system-source-directory
                                                      (asdf:already-loaded-systems))))
                 "--eval" "(let ((*standard-output* (make-broadcast-stream)) (*error-output* (make-broadcast-stream))) (asdf:load-system :sw4rm-sdk))"
                 "--eval" "(defpackage :sw4rm-test (:use :cl))")
           (loop for form in forms
                 collect "--eval"
                 collect (let ((*package* (find-package :cl-user)) (*print-pretty* nil))
                           (prin1-to-string form))))
   :output :string :error-output :output :ignore-error-status t)
    (declare (ignore errors))
    (values output code)))

#+sbcl
(test a-second-process-cannot-overwrite-records
  (with-state-directory (dir)
    (let ((backend (make-json-file-persistence dir))
          (save `(princ (handler-case
                            (save-records (make-json-file-persistence ,(namestring dir)) '(2))
                          (persistence-error (e) e)))))
      (save-records backend '(1))
      (is (search "Another process is writing" (%run-lisp save)))
      (is (equal '(1) (load-records backend)))
      (is (eq :external (nth-value 1 (find-symbol "CLOSE-PERSISTENCE" :sw4rm-sdk))))
      (close-persistence backend)
      (%run-lisp save)
      (is (equal '(2) (load-records backend))))))

#+sbcl
(test concurrent-writers-keep-each-others-secrets
  "Each change is applied to the file as it is, not to what was loaded earlier."
  (with-state-directory (dir)
    (let* ((path (merge-pathnames "s.json" dir))
           (backend (make-file-backend path))
           (thread (bt:make-thread
                    (lambda ()
                      (%run-lisp
                       `(let ((backend (make-file-backend ,(namestring path))))
                          (dotimes (i 5)
                            (set-secret backend (format nil "theirs-~D" i) "v"))))))))
      (dotimes (i 5)
        (set-secret backend (format nil "ours-~D" i) "v")
        (sleep 0.1))
      (bt:join-thread thread)
      (is (= 10 (length (list-secrets (make-file-backend path)))))
      (let ((stale (make-file-backend path)))
        (delete-secret backend "ours-0")
        (set-secret stale "new" "v")
        (is (null (get-secret (make-file-backend path) "ours-0")))))))

(test temporary-files-of-killed-writers-are-removed
  (with-state-directory (dir)
    (let ((path (merge-pathnames "s.json" dir)))
      (%write-text (merge-pathnames ".s-0F0E0D0C-0000-4000-8000-000000000000.tmp" dir) "secret")
      (%write-text (merge-pathnames ".s-mine.tmp" dir) "keep")
      (set-secret (make-file-backend path) "k" "v")
      (is (= 2 (length (%data-files dir)))))))

(test a-failed-save-does-not-change-or-reveal-a-secret
  (with-state-directory (dir)
    (let* ((path (merge-pathnames "s.json" dir))
           (backend (make-file-backend path))
           (trace nil))
      (set-secret backend "k" "old")
      (%write-text path "damaged")
      (block failed
        (handler-bind ((error (lambda (e)
                                (setf trace (with-output-to-string (out)
                                              (princ e out)
                                              (uiop:print-backtrace :stream out)))
                                (return-from failed))))
          (set-secret backend "k" (concatenate 'string "LEAK" "MARK"))))
      (is (search "SET-SECRET" (string-upcase trace)))
      (is (null (search "LEAKMARK" trace)))
      (is (string= "old" (get-secret backend "k")))
      (is (string= "damaged" (uiop:read-file-string path))))))

#+sbcl
(test wrong-arguments-do-not-reveal-a-secret
  "The backtrace of an uncaught error must not show a key that a function received."
  (dolist (form '((create-llm-client :client-type "claude" :api-key (secret))
                  (create-llm-client :client-type "groq" :api-key (list (secret)))
                  (make-anthropic-client :api-key (list (secret)))
                  (make-groq-client :api-key (list (secret)))
                  (set-secret (make-file-backend "/nonexistent/s.json") :name (secret))
                  (set-secret (make-file-backend "/nonexistent/s.json") "k" (list (secret)))
                  (set-secret (make-env-backend) "k" (secret))
                  (store-secret (make-instance 'secret-resolver) "k" (secret))))
    (multiple-value-bind (output code)
        (%run-lisp '(defun secret () (concatenate 'string "LEAK" "MARK"))
                   ;; Compiled, so that the caller's own frame holds no secret.
                   `(defun caller () ,form (values))
                   '(compile 'caller)
                   '(caller))
      (is (= 1 code) "~S did not fail" form)
      (is (search "Unhandled" output))
      (is (search "CALLER" output))
      (is (null (search "LEAKMARK" output)) "~S shows the secret" form))))

#+sbcl
(test activity-entries-can-be-saved
  (with-state-directory (dir)
    (let ((buffer (make-instance 'activity-buffer))
          (backend (make-json-file-persistence dir)))
      (upsert-activity buffer :task-id "t" :repo-id "r" :description "d")
      (is (= 1 (save-records backend (list-buffer-activities buffer))))
      (let ((record (first (load-records backend))))
        (is (equal '("t" "r" nil "d")
                   (mapcar (lambda (key) (cdr (assoc key record)))
                           '(:task-id :repo-id :branch :description))))
        (is (integerp (cdr (assoc :timestamp record)))))
      ;; A structure of Lisp itself is no record.
      (signals persistence-error (save-records backend (list #p"x")))
      (is (= 1 (length (load-records backend)))))))

(test default-resolver-asks-the-environment-first
  (let* ((first (make-env-backend "A_")) (second (make-env-backend "B_"))
         (resolver (make-instance 'secret-resolver)))
    (add-backend resolver first)
    (add-backend resolver second)
    (is (equal (list first second) (sw4rm-sdk::resolver-backends resolver)))))


;;; =======================================================================
;;;  2. ACK Manager
;;; =======================================================================

(def-suite ack-manager-suite :description "ACK lifecycle manager tests"
  :in sw4rm-suite)
(in-suite ack-manager-suite)

;; -- Construction ---------------------------------------------------------

(test make-ack-manager-basic
  "Creating an ack-manager with defaults should succeed."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (is (string= "agent-1" (sw4rm-sdk::ack-manager-agent-id mgr)))
    (is (= 0 (sw4rm-sdk::ack-manager-count mgr)))
    (is (eq t (sw4rm-sdk::ack-manager-auto-ack-p mgr)))
    (is (= 10 (sw4rm-sdk::ack-manager-ack-timeout-seconds mgr)))))

(test make-ack-manager-custom-timeout
  "Creating an ack-manager with a custom timeout should store the value."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-2" :ack-timeout-seconds 30)))
    (is (= 30 (sw4rm-sdk::ack-manager-ack-timeout-seconds mgr)))))

(test make-ack-manager-auto-ack-disabled
  "Creating an ack-manager with auto-ack-p NIL should store the value."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-3" :auto-ack-p nil)))
    (is (eq nil (sw4rm-sdk::ack-manager-auto-ack-p mgr)))))

(test make-ack-manager-empty-agent-id-signals
  "Creating an ack-manager with an empty agent-id must signal validation-error."
  (signals sw4rm-sdk::validation-error
    (sw4rm-sdk::make-ack-manager "")))

(test make-ack-manager-invalid-timeout-signals
  "Creating an ack-manager with a non-positive timeout must signal validation-error."
  (signals sw4rm-sdk::validation-error
    (sw4rm-sdk::make-ack-manager "agent-x" :ack-timeout-seconds 0)))

;; -- track-outgoing -------------------------------------------------------

(test track-outgoing-creates-record
  "track-outgoing must create a record with direction :OUT and stage UNSPECIFIED."
  (let* ((mgr (sw4rm-sdk::make-ack-manager "agent-1"))
         (rec (sw4rm-sdk::track-outgoing mgr "msg-001")))
    (is (string= "msg-001" (sw4rm-sdk::ack-record-message-id rec)))
    (is (= sw4rm-sdk::+ack-stage-unspecified+ (sw4rm-sdk::ack-record-stage rec)))
    (is (eq :out (sw4rm-sdk::ack-record-direction rec)))
    (is (= 1 (sw4rm-sdk::ack-manager-count mgr)))))

(test track-outgoing-duplicate-signals
  "track-outgoing must signal validation-error for a duplicate message-id."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (signals sw4rm-sdk::validation-error
      (sw4rm-sdk::track-outgoing mgr "msg-001"))))

;; -- track-incoming -------------------------------------------------------

(test track-incoming-creates-record
  "track-incoming must create a record with direction :IN and stage RECEIVED."
  (let* ((mgr (sw4rm-sdk::make-ack-manager "agent-1"))
         (rec (sw4rm-sdk::track-incoming mgr "msg-100")))
    (is (string= "msg-100" (sw4rm-sdk::ack-record-message-id rec)))
    (is (= sw4rm-sdk::+received+ (sw4rm-sdk::ack-record-stage rec)))
    (is (eq :in (sw4rm-sdk::ack-record-direction rec)))))

(test track-incoming-duplicate-signals
  "track-incoming must signal validation-error for a duplicate message-id."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-incoming mgr "msg-100")
    (signals sw4rm-sdk::validation-error
      (sw4rm-sdk::track-incoming mgr "msg-100"))))

;; -- update-ack -----------------------------------------------------------

(test update-ack-changes-stage
  "update-ack must update the stage on a tracked record."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (let ((rec (sw4rm-sdk::update-ack mgr "msg-001" sw4rm-sdk::+received+)))
      (is (= sw4rm-sdk::+received+ (sw4rm-sdk::ack-record-stage rec))))))

(test update-ack-with-error-code
  "update-ack must update the error code when supplied."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (sw4rm-sdk::update-ack mgr "msg-001" sw4rm-sdk::+failed+
                       :error-code sw4rm-sdk::+ack-timeout+)
    (let ((rec (sw4rm-sdk::ack-manager-get mgr "msg-001")))
      (is (= sw4rm-sdk::+failed+ (sw4rm-sdk::ack-record-stage rec)))
      (is (= sw4rm-sdk::+ack-timeout+ (sw4rm-sdk::ack-record-error-code rec))))))

(test update-ack-with-note
  "update-ack must update the note when supplied."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (sw4rm-sdk::update-ack mgr "msg-001" sw4rm-sdk::+rejected+
                       :note "payload too large")
    (let ((rec (sw4rm-sdk::ack-manager-get mgr "msg-001")))
      (is (string= "payload too large" (sw4rm-sdk::ack-record-note rec))))))

(test update-ack-unknown-message-signals
  "update-ack for an untracked message must signal sw4rm-error."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (signals sw4rm-sdk::sw4rm-error
      (sw4rm-sdk::update-ack mgr "nonexistent" sw4rm-sdk::+received+))))

;; -- get-unacked ----------------------------------------------------------

(test get-unacked-returns-non-terminal
  "get-unacked must return only records in non-terminal stages."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (sw4rm-sdk::track-outgoing mgr "msg-002")
    (sw4rm-sdk::track-outgoing mgr "msg-003")
    ;; Advance msg-002 to FULFILLED (terminal)
    (sw4rm-sdk::update-ack mgr "msg-002" sw4rm-sdk::+fulfilled+)
    (let ((unacked (sw4rm-sdk::get-unacked mgr)))
      ;; msg-001 and msg-003 remain non-terminal
      (is (= 2 (length unacked)))
      (is (every (lambda (r)
                   (not (sw4rm-sdk::terminal-ack-stage-p
                         (sw4rm-sdk::ack-record-stage r))))
                 unacked)))))

(test get-unacked-filters-by-direction
  "get-unacked with :direction must filter correctly."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "out-001")
    (sw4rm-sdk::track-incoming mgr "in-001")
    (let ((out-only (sw4rm-sdk::get-unacked mgr :direction :out))
          (in-only  (sw4rm-sdk::get-unacked mgr :direction :in)))
      (is (= 1 (length out-only)))
      (is (eq :out (sw4rm-sdk::ack-record-direction (first out-only))))
      (is (= 1 (length in-only)))
      (is (eq :in (sw4rm-sdk::ack-record-direction (first in-only)))))))

(test get-unacked-empty-when-all-terminal
  "get-unacked must return empty list when all messages are terminal."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (sw4rm-sdk::update-ack mgr "msg-001" sw4rm-sdk::+fulfilled+)
    (is (null (sw4rm-sdk::get-unacked mgr)))))

;; -- remove-ack -----------------------------------------------------------

(test remove-ack-returns-record
  "remove-ack must return the removed record."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (sw4rm-sdk::track-outgoing mgr "msg-001")
    (let ((removed (sw4rm-sdk::remove-ack mgr "msg-001")))
      (is (not (null removed)))
      (is (string= "msg-001" (sw4rm-sdk::ack-record-message-id removed)))
      (is (= 0 (sw4rm-sdk::ack-manager-count mgr))))))

(test remove-ack-nonexistent-returns-nil
  "remove-ack for an untracked message must return NIL."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1")))
    (is (null (sw4rm-sdk::remove-ack mgr "nonexistent")))))

;; -- terminal-ack-stage-p -------------------------------------------------

(test terminal-stages-are-terminal
  "FULFILLED, REJECTED, FAILED, and TIMED_OUT must be terminal."
  (is (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+fulfilled+))
  (is (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+rejected+))
  (is (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+failed+))
  (is (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+timed-out+)))

(test non-terminal-stages-are-not-terminal
  "UNSPECIFIED, RECEIVED, and READ must not be terminal."
  (is (not (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+ack-stage-unspecified+)))
  (is (not (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+received+)))
  (is (not (sw4rm-sdk::terminal-ack-stage-p sw4rm-sdk::+read+))))

;; -- reconcile-stale ------------------------------------------------------

(test reconcile-stale-finds-old-records
  "reconcile-stale must return records older than the timeout threshold."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1" :ack-timeout-seconds 1)))
    ;; Track a message and manually backdate its timestamp
    (sw4rm-sdk::track-outgoing mgr "msg-old")
    (let ((rec (sw4rm-sdk::ack-manager-get mgr "msg-old")))
      ;; Set timestamp to 5 seconds ago (well past 1-second timeout)
      (setf (sw4rm-sdk::ack-record-timestamp-ms rec)
            (- (sw4rm-sdk::current-time-ms) 5000)))
    (let ((stale (sw4rm-sdk::reconcile-stale mgr)))
      (is (= 1 (length stale)))
      (is (string= "msg-old"
                    (sw4rm-sdk::ack-record-message-id (first stale)))))))

(test reconcile-stale-ignores-terminal
  "reconcile-stale must not return records in terminal stages even if old."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1" :ack-timeout-seconds 1)))
    (sw4rm-sdk::track-outgoing mgr "msg-done")
    (sw4rm-sdk::update-ack mgr "msg-done" sw4rm-sdk::+fulfilled+)
    ;; Backdate the record
    (let ((rec (sw4rm-sdk::ack-manager-get mgr "msg-done")))
      (setf (sw4rm-sdk::ack-record-timestamp-ms rec)
            (- (sw4rm-sdk::current-time-ms) 5000)))
    (is (null (sw4rm-sdk::reconcile-stale mgr)))))

(test reconcile-stale-ignores-recent
  "reconcile-stale must not return recently-created records."
  (let ((mgr (sw4rm-sdk::make-ack-manager "agent-1" :ack-timeout-seconds 60)))
    (sw4rm-sdk::track-outgoing mgr "msg-fresh")
    (is (null (sw4rm-sdk::reconcile-stale mgr)))))

;; -- make-ack-record validation -------------------------------------------

(test make-ack-record-requires-message-id
  "make-ack-record must signal validation-error when message-id is empty."
  (signals sw4rm-sdk::validation-error
    (sw4rm-sdk::make-ack-record :message-id "")))

(test make-ack-record-rejects-invalid-direction
  "make-ack-record must signal validation-error for invalid direction."
  (signals sw4rm-sdk::validation-error
    (sw4rm-sdk::make-ack-record :message-id "test" :direction :sideways)))

(test make-ack-record-defaults
  "make-ack-record defaults should match spec expectations."
  (let ((rec (sw4rm-sdk::make-ack-record :message-id "test-id")))
    (is (= sw4rm-sdk::+ack-stage-unspecified+ (sw4rm-sdk::ack-record-stage rec)))
    (is (= sw4rm-sdk::+error-code-unspecified+ (sw4rm-sdk::ack-record-error-code rec)))
    (is (eq :out (sw4rm-sdk::ack-record-direction rec)))
    (is (string= "" (sw4rm-sdk::ack-record-note rec)))
    (is (> (sw4rm-sdk::ack-record-timestamp-ms rec) 0))))


;;; =======================================================================
;;;  3. Control Types
;;; =======================================================================

(def-suite control-suite :description "Control message type tests"
  :in sw4rm-suite)
(in-suite control-suite)

;; -- Content type constants -----------------------------------------------

(test ct-scheduler-command-v1-value
  "Scheduler command content type must match the canonical MIME string."
  (is (string= "application/vnd.sw4rm.scheduler.command+json;v=1"
                sw4rm-sdk::+ct-scheduler-command-v1+)))

(test ct-agent-report-v1-value
  "Agent report content type must match the canonical MIME string."
  (is (string= "application/vnd.sw4rm.agent.report+json;v=1"
                sw4rm-sdk::+ct-agent-report-v1+)))

;; -- scheduler-stage conversions ------------------------------------------

(test scheduler-stage-to-string-prompt
  "scheduler-stage-to-string for :PROMPT must return \"prompt\"."
  (is (string= "prompt" (sw4rm-sdk::scheduler-stage-to-string :prompt))))

(test scheduler-stage-to-string-plan
  "scheduler-stage-to-string for :PLAN must return \"plan\"."
  (is (string= "plan" (sw4rm-sdk::scheduler-stage-to-string :plan))))

(test scheduler-stage-to-string-run
  "scheduler-stage-to-string for :RUN must return \"run\"."
  (is (string= "run" (sw4rm-sdk::scheduler-stage-to-string :run))))

(test scheduler-stage-to-string-invalid-signals
  "scheduler-stage-to-string for an invalid keyword must signal a type-error."
  (signals type-error
    (sw4rm-sdk::scheduler-stage-to-string :invalid)))

(test string-to-scheduler-stage-prompt
  "string-to-scheduler-stage for \"prompt\" must return :PROMPT."
  (is (eq :prompt (sw4rm-sdk::string-to-scheduler-stage "prompt"))))

(test string-to-scheduler-stage-case-insensitive
  "string-to-scheduler-stage must be case-insensitive."
  (is (eq :plan (sw4rm-sdk::string-to-scheduler-stage "Plan")))
  (is (eq :run  (sw4rm-sdk::string-to-scheduler-stage "RUN"))))

(test string-to-scheduler-stage-invalid-signals
  "string-to-scheduler-stage for an invalid string must signal an error."
  (signals type-error
    (sw4rm-sdk::string-to-scheduler-stage "execute")))

;; -- SchedulerCommandV1 ---------------------------------------------------

(test make-scheduler-command-v1-basic
  "Creating a SchedulerCommandV1 with stage only."
  (let ((cmd (sw4rm-sdk::make-scheduler-command-v1 :prompt)))
    (is (eq :prompt (sw4rm-sdk::scheduler-command-v1-stage cmd)))
    (is (null (sw4rm-sdk::scheduler-command-v1-input cmd)))))

(test make-scheduler-command-v1-with-input
  "Creating a SchedulerCommandV1 with stage and input."
  (let* ((input '((:task . "analyze") (:depth . 3)))
         (cmd (sw4rm-sdk::make-scheduler-command-v1 :run :input input)))
    (is (eq :run (sw4rm-sdk::scheduler-command-v1-stage cmd)))
    (is (equal input (sw4rm-sdk::scheduler-command-v1-input cmd)))))

(test scheduler-command-v1-to-alist-no-input
  "to-alist for a command without input should contain only :STAGE."
  (let* ((cmd (sw4rm-sdk::make-scheduler-command-v1 :plan))
         (alist (sw4rm-sdk::scheduler-command-v1-to-alist cmd)))
    (is (string= "plan" (cdr (assoc :stage alist))))
    ;; No :INPUT key when input is NIL
    (is (null (assoc :input alist)))))

(test scheduler-command-v1-to-alist-with-input
  "to-alist for a command with input should contain both :STAGE and :INPUT."
  (let* ((input '((:key . "value")))
         (cmd (sw4rm-sdk::make-scheduler-command-v1 :prompt :input input))
         (alist (sw4rm-sdk::scheduler-command-v1-to-alist cmd)))
    (is (string= "prompt" (cdr (assoc :stage alist))))
    (is (equal input (cdr (assoc :input alist))))))

(test alist-to-scheduler-command-v1-roundtrip
  "alist-to-scheduler-command-v1 should reconstruct the original command."
  (let* ((original (sw4rm-sdk::make-scheduler-command-v1 :run
                     :input '((:x . 1))))
         (alist (sw4rm-sdk::scheduler-command-v1-to-alist original))
         (reconstructed (sw4rm-sdk::alist-to-scheduler-command-v1 alist)))
    (is (eq :run (sw4rm-sdk::scheduler-command-v1-stage reconstructed)))
    (is (equal '((:x . 1))
               (sw4rm-sdk::scheduler-command-v1-input reconstructed)))))

;; -- AgentReportFileV1 ----------------------------------------------------

(test make-agent-report-file-v1-basic
  "Creating an AgentReportFileV1 should store path and b64."
  (let ((f (sw4rm-sdk::make-agent-report-file-v1 "src/main.py" "aGVsbG8=")))
    (is (string= "src/main.py" (sw4rm-sdk::agent-report-file-v1-path f)))
    (is (string= "aGVsbG8=" (sw4rm-sdk::agent-report-file-v1-b64 f)))))

(test agent-report-file-v1-alist-roundtrip
  "AgentReportFileV1 should survive alist roundtrip."
  (let* ((original (sw4rm-sdk::make-agent-report-file-v1 "docs/readme.md" "ZGJVZQ=="))
         (alist (sw4rm-sdk::agent-report-file-v1-to-alist original))
         (rebuilt (sw4rm-sdk::alist-to-agent-report-file-v1 alist)))
    (is (string= (sw4rm-sdk::agent-report-file-v1-path original)
                  (sw4rm-sdk::agent-report-file-v1-path rebuilt)))
    (is (string= (sw4rm-sdk::agent-report-file-v1-b64 original)
                  (sw4rm-sdk::agent-report-file-v1-b64 rebuilt)))))

;; -- AgentReportV1 --------------------------------------------------------

(test make-agent-report-v1-minimal
  "Creating an AgentReportV1 with no fields should succeed."
  (let ((rpt (sw4rm-sdk::make-agent-report-v1)))
    (is (null (sw4rm-sdk::agent-report-v1-agent-id rpt)))
    (is (null (sw4rm-sdk::agent-report-v1-stage rpt)))
    (is (null (sw4rm-sdk::agent-report-v1-success rpt)))
    (is (null (sw4rm-sdk::agent-report-v1-files rpt)))
    (is (null (sw4rm-sdk::agent-report-v1-logs rpt)))
    (is (null (sw4rm-sdk::agent-report-v1-error rpt)))))

(test make-agent-report-v1-full
  "Creating an AgentReportV1 with all fields populated."
  (let* ((file (sw4rm-sdk::make-agent-report-file-v1 "out.txt" "Zm9v"))
         (rpt (sw4rm-sdk::make-agent-report-v1
                :agent-id "agent-7"
                :stage "generate"
                :success :true
                :files (list file)
                :logs '("line1" "line2")
                :error nil)))
    (is (string= "agent-7" (sw4rm-sdk::agent-report-v1-agent-id rpt)))
    (is (string= "generate" (sw4rm-sdk::agent-report-v1-stage rpt)))
    (is (eq :true (sw4rm-sdk::agent-report-v1-success rpt)))
    (is (= 1 (length (sw4rm-sdk::agent-report-v1-files rpt))))
    (is (equal '("line1" "line2") (sw4rm-sdk::agent-report-v1-logs rpt)))))

(test agent-report-v1-to-alist-omits-nil-fields
  "to-alist should omit fields that are NIL."
  (let* ((rpt (sw4rm-sdk::make-agent-report-v1 :agent-id "a1"))
         (alist (sw4rm-sdk::agent-report-v1-to-alist rpt)))
    ;; Only :AGENT-ID should be present
    (is (string= "a1" (cdr (assoc :agent-id alist))))
    (is (null (assoc :stage alist)))
    (is (null (assoc :files alist)))
    (is (null (assoc :logs alist)))
    (is (null (assoc :error alist)))))

(test agent-report-v1-alist-roundtrip
  "AgentReportV1 should survive alist roundtrip."
  (let* ((file (sw4rm-sdk::make-agent-report-file-v1 "a.py" "YQ=="))
         (original (sw4rm-sdk::make-agent-report-v1
                     :agent-id "agent-x"
                     :stage "test"
                     :success :true
                     :files (list file)
                     :logs '("ok")
                     :error nil))
         (alist (sw4rm-sdk::agent-report-v1-to-alist original))
         (rebuilt (sw4rm-sdk::alist-to-agent-report-v1 alist)))
    (is (string= "agent-x" (sw4rm-sdk::agent-report-v1-agent-id rebuilt)))
    (is (string= "test" (sw4rm-sdk::agent-report-v1-stage rebuilt)))
    (is (eq :true (sw4rm-sdk::agent-report-v1-success rebuilt)))
    (is (= 1 (length (sw4rm-sdk::agent-report-v1-files rebuilt))))
    (is (equal '("ok") (sw4rm-sdk::agent-report-v1-logs rebuilt)))))

;; -- Path normalisation ---------------------------------------------------

(test normalize-posix-path-simple
  "Simple path should pass through unchanged."
  (is (string= "src/main.py" (sw4rm-sdk::normalize-posix-path "src/main.py"))))

(test normalize-posix-path-backslashes
  "Backslashes should be converted to forward slashes."
  (is (string= "src/main.py" (sw4rm-sdk::normalize-posix-path "src\\main.py"))))

(test normalize-posix-path-dot-components
  "Current-directory components should be removed."
  (is (string= "src/main.py" (sw4rm-sdk::normalize-posix-path "./src/./main.py"))))

(test normalize-posix-path-dotdot-components
  "Parent-directory components should be resolved."
  (is (string= "main.py" (sw4rm-sdk::normalize-posix-path "src/../main.py"))))

(test normalize-posix-path-duplicate-slashes
  "Duplicate slashes should be collapsed."
  (is (string= "src/main.py" (sw4rm-sdk::normalize-posix-path "src//main.py"))))

(test normalize-posix-path-complex
  "Complex path with mixed issues."
  (is (string= "b/file.txt"
                (sw4rm-sdk::normalize-posix-path "a/../b/./c/../file.txt"))))

(test normalize-posix-path-empty
  "Empty path should produce empty string."
  (is (string= "" (sw4rm-sdk::normalize-posix-path ""))))

(test normalize-agent-report-paths-normalizes-files
  "normalize-agent-report-paths must normalize all file paths in a report."
  (let* ((f1 (sw4rm-sdk::make-agent-report-file-v1 "src\\..\\out/file.txt" "YQ=="))
         (f2 (sw4rm-sdk::make-agent-report-file-v1 "./docs//readme.md" "Yg=="))
         (rpt (sw4rm-sdk::make-agent-report-v1 :files (list f1 f2)))
         (normalized (sw4rm-sdk::normalize-agent-report-paths rpt))
         (files (sw4rm-sdk::agent-report-v1-files normalized)))
    (is (= 2 (length files)))
    (is (string= "out/file.txt"
                  (sw4rm-sdk::agent-report-file-v1-path (first files))))
    (is (string= "docs/readme.md"
                  (sw4rm-sdk::agent-report-file-v1-path (second files))))))

(test normalize-agent-report-paths-no-files
  "normalize-agent-report-paths on a report with no files returns the same report."
  (let* ((rpt (sw4rm-sdk::make-agent-report-v1 :agent-id "a1"))
         (result (sw4rm-sdk::normalize-agent-report-paths rpt)))
    ;; When no files, the original report object is returned
    (is (eq rpt result))))

(test normalize-agent-report-paths-preserves-other-fields
  "normalize-agent-report-paths must not alter non-file fields."
  (let* ((f (sw4rm-sdk::make-agent-report-file-v1 "a\\b.txt" "YQ=="))
         (rpt (sw4rm-sdk::make-agent-report-v1
                :agent-id "agent-z"
                :stage "build"
                :success :false
                :files (list f)
                :logs '("building...")
                :error "oops"))
         (normalized (sw4rm-sdk::normalize-agent-report-paths rpt)))
    (is (string= "agent-z" (sw4rm-sdk::agent-report-v1-agent-id normalized)))
    (is (string= "build" (sw4rm-sdk::agent-report-v1-stage normalized)))
    (is (eq :false (sw4rm-sdk::agent-report-v1-success normalized)))
    (is (equal '("building...") (sw4rm-sdk::agent-report-v1-logs normalized)))
    (is (string= "oops" (sw4rm-sdk::agent-report-v1-error normalized)))))


;;; =======================================================================
;;;  4. Activity Buffer
;;; =======================================================================
;;;
;;; The activity-buffer uses the :SW4RM-SDK package like all other modules.
;;; We reference some internal symbols via the full package prefix for testing.

(def-suite activity-buffer-suite
  :description "Activity buffer tests (sw4rm-sdk package)"
  :in sw4rm-suite)
(in-suite activity-buffer-suite)

(test activity-buffer-package-exists
  "The SW4RM-SDK package must exist for activity-buffer tests."
  (is (find-package :sw4rm-sdk)))

;; The remaining activity-buffer tests use fully-qualified symbols so they
;; compile even when sw4rm-sdk is not loaded; they will simply fail at
;; runtime with a clear message if the package is absent.
;;
;; We use FUNCALL + INTERN to decouple from compile-time package presence.

(defun %ab-sym (name)
  "Resolve a symbol in the SW4RM-SDK package, or signal an error."
  (or (find-symbol (string-upcase name) :sw4rm-sdk)
      (error "Symbol ~A not found in SW4RM-SDK" name)))

(defun %make-ab (&rest args)
  "Create an activity-buffer via the SW4RM-SDK package."
  (apply #'make-instance (%ab-sym "ACTIVITY-BUFFER") args))

(test activity-buffer-creation
  "Creating an activity-buffer should succeed with defaults."
  (let ((buf (%make-ab)))
    (is (= 0 (funcall (%ab-sym "CURRENT-SIZE") buf)))
    (is (not (funcall (%ab-sym "IS-FULL-P") buf)))))

(test activity-buffer-creation-custom-max
  "Creating an activity-buffer with a custom max-items."
  (let ((buf (%make-ab :max-items 5)))
    (is (= 5 (funcall (%ab-sym "MAX-ITEMS") buf)))))

(test activity-buffer-upsert-and-get
  "Upserting an activity and retrieving it."
  (let ((buf (%make-ab)))
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "task-1" :repo-id "repo-1" :worktree-id "wt-1"
             :branch "main" :description "Testing")
    (is (= 1 (funcall (%ab-sym "CURRENT-SIZE") buf)))
    (let ((entry (funcall (%ab-sym "GET-ACTIVITY") buf
                          :task-id "task-1" :repo-id "repo-1"
                          :worktree-id "wt-1")))
      (is (not (null entry))))))

(test activity-buffer-upsert-updates-existing
  "Upserting with the same key should update, not add a new entry."
  (let ((buf (%make-ab)))
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1"
             :description "first")
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1"
             :description "second")
    (is (= 1 (funcall (%ab-sym "CURRENT-SIZE") buf)))))

(test activity-buffer-full-signals
  "Buffer must signal an error when full and a new entry is added."
  (let ((buf (%make-ab :max-items 1)))
    ;; Fill to capacity
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1")
    ;; New distinct entry must fail
    (signals error
      (funcall (%ab-sym "UPSERT-ACTIVITY") buf
               :task-id "t2" :repo-id "r2" :worktree-id "w2"))))

(test activity-buffer-remove
  "Removing an activity should decrease the size."
  (let ((buf (%make-ab)))
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1")
    (funcall (%ab-sym "REMOVE-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1")
    (is (= 0 (funcall (%ab-sym "CURRENT-SIZE") buf)))))

(test activity-buffer-clear-all
  "clear-all should remove all entries and return the count."
  (let ((buf (%make-ab)))
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1")
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t2" :repo-id "r2" :worktree-id "w2")
    (let ((removed (funcall (%ab-sym "CLEAR-ALL") buf)))
      (is (= 2 removed))
      (is (= 0 (funcall (%ab-sym "CURRENT-SIZE") buf))))))

(test activity-buffer-list-activities-filter-by-task
  "list-activities with :task-id should filter correctly."
  (let ((buf (%make-ab)))
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t1" :repo-id "r1" :worktree-id "w1")
    (funcall (%ab-sym "UPSERT-ACTIVITY") buf
             :task-id "t2" :repo-id "r1" :worktree-id "w2")
    (let ((results (funcall (%ab-sym "LIST-BUFFER-ACTIVITIES") buf :task-id "t1")))
      (is (= 1 (length results))))))


;;; =======================================================================
;;;  5. Client Behavior
;;; =======================================================================
;;;
;;; Verify base-client behavior, local handoff lifecycle semantics, and
;;; workflow client stubs that remain unimplemented.

(def-suite client-stubs-suite
  :description "Client behavior and stub signaling tests"
  :in sw4rm-suite)
(in-suite client-stubs-suite)

;; -- base-client ----------------------------------------------------------

(test base-client-creation
  "Creating a base-client with an address should succeed."
  (let ((c (make-instance 'sw4rm-sdk::base-client
                           :address "localhost:50051")))
    (is (string= "localhost:50051" (sw4rm-sdk::client-address c)))
    (is (= 30000 (sw4rm-sdk::client-timeout-ms c)))
    (is (= 1 (sw4rm-sdk::client-retry-max-attempts c)))
    (is (null (sw4rm-sdk::client-channel c)))))

(test base-client-connect-disconnect
  "connect and disconnect should manage the channel placeholder."
  (let ((c (make-instance 'sw4rm-sdk::base-client
                           :address "localhost:50051")))
    (sw4rm-sdk::connect c)
    (is (not (null (sw4rm-sdk::client-channel c))))
    (sw4rm-sdk::disconnect c)
    (is (null (sw4rm-sdk::client-channel c)))))

(test base-client-ensure-connected-auto-connects
  "ensure-connected must auto-connect a disconnected client."
  (let ((c (make-instance 'sw4rm-sdk::base-client
                           :address "localhost:50051")))
    (sw4rm-sdk::ensure-connected c)
    (is (not (null (sw4rm-sdk::client-channel c))))))

(test base-client-make-metadata
  "make-metadata must produce a proper alist with string keys (R19)."
  (let* ((c (make-instance 'sw4rm-sdk::base-client
                            :address "localhost:50051"))
         (md (sw4rm-sdk::make-metadata c :agent-id "a1" :correlation-id "c1")))
    (is (string= "a1" (cdr (assoc "agent-id" md :test #'string=))))
    (is (string= "c1" (cdr (assoc "correlation-id" md :test #'string=))))))

;; -- handoff-client -------------------------------------------------------

(defun %make-handoff-client ()
  "Create a handoff client instance for tests."
  (make-instance 'sw4rm-sdk::handoff-client
                 :address "localhost:50070"))

(defun %handoff-request (&key
                           (request-id "handoff-1")
                           (from-agent "agent-a")
                           (to-agent "agent-b")
                           (reason "Need specialized processing")
                           budget
                           delegation-policy)
  "Build a valid handoff request plist with optional SW4-004/005 envelopes."
  (let ((request (list :request-id request-id
                       :from-agent from-agent
                       :to-agent to-agent
                       :reason reason
                       :context "ctx"
                       :capabilities-required '("gateway")
                       :priority 5)))
    (when budget
      (setf (getf request :budget) budget))
    (when delegation-policy
      (setf (getf request :delegation-policy) delegation-policy))
    request))

(defun %make-now-ms-fn (timestamps)
  "Return a deterministic NOW function that consumes TIMESTAMPS in order."
  (let ((remaining (copy-list timestamps))
        (last-value (if timestamps (car (last timestamps)) 0)))
    (lambda ()
      (if remaining
          (prog1 (car remaining)
            (setf remaining (cdr remaining)))
          last-value))))

(defun %gateway-peer (agent-id &key
                                 (registration-type sw4rm-sdk::+registration-type-swarm-gateway+)
                                 (capabilities '("plan" "execute")))
  "Build a gateway peer descriptor test value."
  (sw4rm-sdk::make-gateway-peer-descriptor
   :agent-id agent-id
   :registration-type registration-type
   :capabilities capabilities))

(defun %gateway-request (request-id &key (allow-spillover nil))
  "Build a minimal handoff request for gateway redirect-emitter tests."
  (list :request-id request-id
        :from-agent "parent"
        :to-agent "gateway-1"
        :reason "delegate"
        :delegation-policy (list :allow-spillover-routing allow-spillover)))

(defun %normalize-json-key (key)
  "Normalize JSON key names for case-insensitive lookup."
  (let* ((text (string-downcase
                (cond
                  ((symbolp key) (symbol-name key))
                  ((stringp key) key)
                  (t (princ-to-string key)))))
         (hyphenated (substitute #\- #\_ text)))
    (with-output-to-string (out)
      (let ((last-hyphen nil))
        (loop for ch across hyphenated do
          (if (char= ch #\-)
              (unless last-hyphen
                (write-char ch out))
              (write-char ch out))
          (setf last-hyphen (char= ch #\-)))))))

(defun %json-object-get (object wanted-key &optional default)
  "Read WANTED-KEY from OBJECT, where OBJECT is an alist or hash table."
  (let ((normalized-wanted (%normalize-json-key wanted-key)))
    (cond
      ((hash-table-p object)
       (let ((value default)
             (found nil))
         (maphash (lambda (key candidate)
                    (when (string= normalized-wanted (%normalize-json-key key))
                      (setf value candidate)
                      (setf found t)))
                  object)
         (if found value default)))
      ((listp object)
       (let ((entry
               (find normalized-wanted object
                     :test (lambda (wanted candidate)
                             (and (consp candidate)
                                  (string= wanted
                                           (%normalize-json-key (car candidate))))))))
         (if entry (cdr entry) default)))
      (t default))))

(defun %json-array->list (value)
  "Convert VALUE to a proper list for vector/list JSON arrays."
  (cond
    ((vectorp value) (coerce value 'list))
    ((listp value) value)
    (t '())))

(defun %shared-delegation-vector-file-path ()
  "Path to the shared cross-SDK SW4-005 delegation vectors."
  (merge-pathnames
   #P"../../tests/conformance_vectors/sw4_005_delegation_vectors.json"
   (asdf:system-source-directory :sw4rm-sdk)))

(defun %load-shared-delegation-vectors ()
  "Load shared SW4-005 delegation vectors from the repo root."
  (with-open-file (stream (%shared-delegation-vector-file-path) :direction :input)
    (%json-array->list (%json-object-get (json:decode-json stream) "vectors"))))

(defun %rejection-code-from-vector-name (name)
  "Map shared vector rejection code names to protocol constants."
  (let ((normalized (string-upcase (if (symbolp name) (symbol-name name) name))))
    (cond
      ((string= normalized "VALIDATION_ERROR") sw4rm-sdk::+validation-error+)
      ((string= normalized "REDIRECT") sw4rm-sdk::+redirect+)
      ((string= normalized "ACK_TIMEOUT") sw4rm-sdk::+ack-timeout+)
      ((string= normalized "NONE") 0)
      (t (error "Unsupported vector rejection code: ~A" name)))))

(defun %shared-cancellation-vector-file-path ()
  "Path to the shared cross-SDK SW4-004 cancellation vectors."
  (merge-pathnames
   #P"../../tests/conformance_vectors/sw4_004_cancellation_vectors.json"
   (asdf:system-source-directory :sw4rm-sdk)))

(defun %load-shared-cancellation-vectors ()
  "Load shared SW4-004 cancellation vectors from the repo root."
  (with-open-file (stream (%shared-cancellation-vector-file-path) :direction :input)
    (%json-array->list (%json-object-get (json:decode-json stream) "vectors"))))

(defun %cancellation-code-from-vector-name (name)
  "Map shared cancellation vector error-code names to protocol constants."
  (let ((normalized (string-upcase (if (symbolp name) (symbol-name name) name))))
    (cond
      ((string= normalized "ERROR_CODE_UNSPECIFIED") sw4rm-sdk::+error-code-unspecified+)
      ((string= normalized "FORCED_PREEMPTION") sw4rm-sdk::+forced-preemption+)
      (t (error "Unsupported cancellation vector code: ~A" name)))))

(test handoff-client-creation
  "Creating a handoff-client should succeed."
  (let ((c (%make-handoff-client)))
    (is (typep c 'sw4rm-sdk::handoff-client))
    (is (typep c 'sw4rm-sdk::base-client))))

(test handoff-initiate-creates-pending-and-status
  "initiate-handoff should store a pending request and status."
  (let* ((c (%make-handoff-client))
         (response (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-123")))
         (pending (sw4rm-sdk::get-pending-handoffs c "agent-b"))
         (status (sw4rm-sdk::get-handoff-status c "handoff-123")))
    (is (eq t (getf response :accepted)))
    (is (eq :pending (getf response :status)))
    (is (string= "handoff-123" (getf response :handoff-id)))
    (is (= 1 (length pending)))
    (is (string= "handoff-123" (getf (first pending) :request-id)))
    (is (eq :pending (getf status :status)))))

(test handoff-initiate-validates-budget-deadline
  "Cross-swarm handoff requires budget.deadline-epoch-ms."
  (let ((c (%make-handoff-client)))
    (signals sw4rm-sdk::validation-error
      (sw4rm-sdk::initiate-handoff
       c
       (%handoff-request
        :request-id "handoff-no-deadline"
        :budget '(:token-budget-remaining 1000
                  :deadline-epoch-ms 0))))))

(test handoff-initiate-normalizes-delegation-policy
  "initiate-handoff should normalize optional policy values."
  (let* ((c (%make-handoff-client))
         (_request-created
           (sw4rm-sdk::initiate-handoff
            c
            (%handoff-request
             :request-id "handoff-policy"
             :budget '(:deadline-epoch-ms 1700000000000)
             :delegation-policy
             '(:max-retries-on-overloaded 4
               :initial-backoff-ms 0
               :backoff-multiplier 0
               :max-backoff-ms 0
               :allow-spillover-routing t
               :max-redirects 3))))
         (pending (sw4rm-sdk::get-pending-handoffs c "agent-b"))
         (policy (getf (first pending) :delegation-policy)))
    (declare (ignore _request-created))
    (is (= 4 (getf policy :max-retries-on-overloaded)))
    (is (= sw4rm-sdk::+default-initial-backoff-ms+
           (getf policy :initial-backoff-ms)))
    (is (= sw4rm-sdk::+default-backoff-multiplier+
           (getf policy :backoff-multiplier)))
    (is (= sw4rm-sdk::+default-max-backoff-ms+
           (getf policy :max-backoff-ms)))
    (is (eq t (getf policy :allow-spillover-routing)))
    (is (= 3 (getf policy :max-redirects)))))

(test handoff-accept-updates-status-and-removes-pending
  "accept-handoff should transition to :accepted and clear pending list."
  (let ((c (%make-handoff-client)))
    (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-accept"))
    (let ((response (sw4rm-sdk::accept-handoff c "handoff-accept")))
      (is (eq :accepted (getf response :status)))
      (is (string= "agent-b" (getf response :accepting-agent))))
    (is (null (sw4rm-sdk::get-pending-handoffs c "agent-b")))))

(test handoff-reject-default-and-overload-metadata
  "reject-handoff should support default, OVERLOADED, and REDIRECT metadata."
  (let ((c (%make-handoff-client)))
    (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-default-reject"))
    (let ((default-reject (sw4rm-sdk::reject-handoff c "handoff-default-reject" "busy")))
      (is (eq :rejected (getf default-reject :status)))
      (is (= sw4rm-sdk::+error-code-unspecified+
             (getf default-reject :rejection-code))))

    (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-overloaded"))
    (let ((overloaded
            (sw4rm-sdk::reject-handoff-with-options
             c
             "handoff-overloaded"
             "overloaded"
             :rejection-code sw4rm-sdk::+overloaded+
             :retry-after-ms 1200)))
      (is (= sw4rm-sdk::+overloaded+ (getf overloaded :rejection-code)))
      (is (= 1200 (getf overloaded :retry-after-ms)))
      (is (null (getf overloaded :redirect-to-agent-id))))

    (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-redirect"))
    (let ((redirect
            (sw4rm-sdk::reject-handoff-with-options
             c
             "handoff-redirect"
             "redirect"
             :rejection-code sw4rm-sdk::+redirect+
             :redirect-to-agent-id "agent-c")))
      (is (= sw4rm-sdk::+redirect+ (getf redirect :rejection-code)))
      (is (string= "agent-c" (getf redirect :redirect-to-agent-id)))
      (is (null (getf redirect :retry-after-ms))))))

(test handoff-reject-normalizes-blank-redirect-metadata
  "reject-handoff-with-options should drop blank redirect target metadata."
  (let ((c (%make-handoff-client)))
    (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-blank-redirect"))
    (let ((response
            (sw4rm-sdk::reject-handoff-with-options
             c
             "handoff-blank-redirect"
             "redirect"
             :rejection-code sw4rm-sdk::+redirect+
             :redirect-to-agent-id (concatenate 'string "   " (string #\Tab) "  "))))
      (is (= sw4rm-sdk::+redirect+ (getf response :rejection-code)))
      (is (null (getf response :redirect-to-agent-id))))))

(test gateway-emits-redirect-when-spillover-enabled-and-healthy-peer-available
  "gateway redirect-emitter should emit REDIRECT when a healthy peer is eligible."
  (let ((gateway
          (make-instance 'sw4rm-sdk::gateway-redirect-emitter
                         :agent-id "gateway-1"
                         :capabilities '("plan" "execute")
                         :peer-descriptors
                         (list (%gateway-peer "worker-1"
                                              :registration-type
                                              sw4rm-sdk::+registration-type-standard-agent+)
                               (%gateway-peer "gateway-2")))))
    (let ((response (sw4rm-sdk::emit-overloaded-response
                     gateway
                     (%gateway-request "req-redirect" :allow-spillover t))))
      (is (null (getf response :accepted)))
      (is (= sw4rm-sdk::+redirect+ (getf response :rejection-code)))
      (is (= 0 (getf response :retry-after-ms)))
      (is (string= "gateway-2" (getf response :redirect-to-agent-id))))))

(test gateway-falls-back-to-overloaded-when-spillover-disabled
  "gateway redirect-emitter should emit OVERLOADED when spillover is disabled."
  (let ((gateway
          (make-instance 'sw4rm-sdk::gateway-redirect-emitter
                         :agent-id "gateway-1"
                         :capabilities '("plan" "execute")
                         :retry-after-ms 222
                         :peer-descriptors (list (%gateway-peer "gateway-2")))))
    (let ((response (sw4rm-sdk::emit-overloaded-response
                     gateway
                     (%gateway-request "req-no-spillover" :allow-spillover nil))))
      (is (null (getf response :accepted)))
      (is (= sw4rm-sdk::+overloaded+ (getf response :rejection-code)))
      (is (= 222 (getf response :retry-after-ms)))
      (is (null (getf response :redirect-to-agent-id))))))

(test gateway-filters-stale-non-serving-and-cooldown-peers
  "gateway redirect-emitter should exclude stale/non-serving/cooldown peers."
  (let ((clock-ms 200000))
    (let ((gateway
            (make-instance 'sw4rm-sdk::gateway-redirect-emitter
                           :agent-id "gateway-1"
                           :capabilities '("plan" "execute")
                           :now-ms-fn (lambda () clock-ms)
                           :peer-descriptors
                           (list (%gateway-peer "peer-stale")
                                 (%gateway-peer "peer-initializing")
                                 (%gateway-peer "peer-cooldown")
                                 (%gateway-peer "peer-shutting-down")
                                 (%gateway-peer "peer-healthy")))))
      (sw4rm-sdk::update-peer-runtime-state
       gateway
       "peer-stale"
       :state sw4rm-sdk::+running+
       :last-heartbeat-ms (- clock-ms 120000))
      (sw4rm-sdk::touch-peer-heartbeat
       gateway
       "peer-initializing"
       :state sw4rm-sdk::+initializing+)
      (sw4rm-sdk::touch-peer-heartbeat
       gateway
       "peer-cooldown"
       :state sw4rm-sdk::+running+)
      (sw4rm-sdk::record-peer-overloaded
       gateway
       "peer-cooldown"
       :retry-after-ms 15000)
      (sw4rm-sdk::touch-peer-heartbeat
       gateway
       "peer-shutting-down"
       :state sw4rm-sdk::+shutting-down+)
      (sw4rm-sdk::touch-peer-heartbeat
       gateway
       "peer-healthy"
       :state sw4rm-sdk::+running+)

      (let ((response (sw4rm-sdk::emit-overloaded-response
                       gateway
                       (%gateway-request "req-health-filter" :allow-spillover t))))
        (is (null (getf response :accepted)))
        (is (= sw4rm-sdk::+redirect+ (getf response :rejection-code)))
        (is (string= "peer-healthy" (getf response :redirect-to-agent-id)))))))

(test gateway-uses-round-robin-selection-across-healthy-peers
  "gateway redirect-emitter should round-robin across healthy eligible peers."
  (let ((clock-ms 10000))
    (let ((gateway
            (make-instance 'sw4rm-sdk::gateway-redirect-emitter
                           :agent-id "gateway-1"
                           :capabilities '("plan" "execute")
                           :now-ms-fn (lambda () clock-ms)
                           :peer-descriptors
                           (list (%gateway-peer "peer-1")
                                 (%gateway-peer "peer-2")
                                 (%gateway-peer "peer-3"))))
          (seen '()))
      (sw4rm-sdk::touch-peer-heartbeat gateway "peer-1" :state sw4rm-sdk::+running+)
      (sw4rm-sdk::touch-peer-heartbeat gateway "peer-2" :state sw4rm-sdk::+running+)
      (sw4rm-sdk::touch-peer-heartbeat gateway "peer-3" :state sw4rm-sdk::+running+)

      (dotimes (idx 6)
        (let ((response
                (sw4rm-sdk::emit-overloaded-response
                 gateway
                 (%gateway-request (format nil "req-rr-~D" idx) :allow-spillover t))))
          (push (or (getf response :redirect-to-agent-id) "") seen)))
      (setf seen (nreverse seen))
      (is (equal '("peer-1" "peer-2" "peer-3" "peer-1" "peer-2" "peer-3")
                 seen)))))

(test handoff-delegate-to-swarm-shared-conformance-vectors
  "delegate-to-swarm should execute shared SW4-005 cross-SDK vectors."
  (dolist (vector (%load-shared-delegation-vectors))
    (let* ((vector-id (%json-object-get vector "id"))
           (budget (%json-object-get vector "budget"))
           (policy (%json-object-get vector "policy"))
           (expected (%json-object-get vector "expected"))
           (redirect-map (%json-object-get vector "redirect_map"))
           (accept-agents (%json-array->list (%json-object-get vector "accept_agents" '())))
           (attempts '())
           (response
             (sw4rm-sdk::delegate-to-swarm
              (lambda (request)
                (let* ((to-agent (getf request :to-agent))
                       (target-agent (%json-object-get redirect-map to-agent)))
                  (push to-agent attempts)
                  (cond
                    ((member to-agent accept-agents :test #'string=)
                     (list :request-id (getf request :request-id)
                           :accepted t
                           :status :accepted
                           :rejection-code 0))
                    (target-agent
                     (list :request-id (getf request :request-id)
                           :accepted nil
                           :status :rejected
                           :rejection-code sw4rm-sdk::+redirect+
                           :redirect-to-agent-id target-agent))
                    (t
                     (error "Vector ~A missing redirect target for ~A" vector-id to-agent)))))
              :request-id (%json-object-get vector "request_id")
              :from-agent (%json-object-get vector "from_agent")
              :to-agent (%json-object-get vector "to_agent")
              :reason (%json-object-get vector "reason")
              :budget (list :deadline-epoch-ms (%json-object-get budget "deadline_epoch_ms")
                            :wall-time-remaining-ms (%json-object-get budget "wall_time_remaining_ms"))
              :delegation-policy (list :allow-spillover-routing
                                       (not (null (%json-object-get policy "allow_spillover_routing")))
                                       :max-redirects (%json-object-get policy "max_redirects"))
              :now-ms-fn (let ((now-ms (%json-object-get vector "now_ms_epoch_ms"
                                                          (- (%json-object-get budget "deadline_epoch_ms") 1000))))
                           (lambda () now-ms))
              :sleep-seconds-fn (lambda (_seconds) (declare (ignore _seconds)) nil)
              :rand-uniform-fn (lambda (low _high) (declare (ignore _high)) low))))
      (setf attempts (nreverse attempts))
      (is (eql (not (null (%json-object-get expected "accepted")))
               (not (null (getf response :accepted)))))
      (is (= (%rejection-code-from-vector-name (%json-object-get expected "rejection_code"))
             (getf response :rejection-code)))
      (is (equal (%json-array->list (%json-object-get expected "attempts"))
                 attempts))
      (let ((reason-needle (%json-object-get expected "reason_contains")))
        (when reason-needle
          (is (search (string-downcase reason-needle)
                      (string-downcase (or (getf response :rejection-reason) ""))))))
      (let ((expected-redirect (%json-object-get expected "redirect_to_agent_id")))
        (when expected-redirect
          (is (string= expected-redirect
                       (or (getf response :redirect-to-agent-id) ""))))))))

(test handoff-delegate-to-swarm-redirect-validation-precedes-bound-fallback
  "delegate-to-swarm validates redirect target metadata before redirect-bound fallback."
  (let ((attempt 0))
    (let ((response
            (sw4rm-sdk::delegate-to-swarm
             (lambda (_request)
               (declare (ignore _request))
               (incf attempt)
               (cond
                 ((= attempt 1)
                  (list :accepted nil
                        :status :rejected
                        :rejection-code sw4rm-sdk::+redirect+
                        :redirect-to-agent-id "agent-c"))
                 ((= attempt 2)
                  (list :accepted nil
                        :status :rejected
                        :rejection-code sw4rm-sdk::+redirect+
                        :redirect-to-agent-id "agent-d"))
                 (t
                  (list :accepted nil
                        :status :rejected
                        :rejection-code sw4rm-sdk::+redirect+
                        :redirect-to-agent-id "   "))))
             :request-id "delegate-redirect-validation-ordering"
             :from-agent "agent-a"
             :to-agent "agent-b"
             :reason "delegation-needed"
             :budget '(:deadline-epoch-ms 100000
                       :wall-time-remaining-ms 5000)
             :delegation-policy '(:allow-spillover-routing t
                                  :max-redirects 2)
             :now-ms-fn (%make-now-ms-fn '(1000 1001 1002 1003 1004 1005))
             :sleep-seconds-fn (lambda (_seconds) (declare (ignore _seconds)) nil)
             :rand-uniform-fn (lambda (low _high) (declare (ignore _high)) low))))
      (is (= 3 attempt))
      (is (= sw4rm-sdk::+validation-error+ (getf response :rejection-code)))
      (is (search "missing non-empty redirect_to_agent_id"
                  (getf response :rejection-reason))))))

(test handoff-delegate-to-swarm-detects-redirect-loops
  "delegate-to-swarm should reject redirect loops with VALIDATION_ERROR."
  (let ((attempt 0))
    (let ((response
            (sw4rm-sdk::delegate-to-swarm
             (lambda (_request)
               (declare (ignore _request))
               (incf attempt)
               (if (= attempt 1)
                   (list :accepted nil
                         :status :rejected
                         :rejection-code sw4rm-sdk::+redirect+
                         :redirect-to-agent-id "agent-c")
                   (list :accepted nil
                         :status :rejected
                         :rejection-code sw4rm-sdk::+redirect+
                         :redirect-to-agent-id "agent-b")))
             :request-id "delegate-redirect-loop"
             :from-agent "agent-a"
             :to-agent "agent-b"
             :reason "delegation-needed"
             :budget '(:deadline-epoch-ms 100000
                       :wall-time-remaining-ms 5000)
             :delegation-policy '(:allow-spillover-routing t
                                  :max-redirects 4)
             :now-ms-fn (%make-now-ms-fn '(1000 1001 1002 1003))
             :sleep-seconds-fn (lambda (_seconds) (declare (ignore _seconds)) nil)
             :rand-uniform-fn (lambda (low _high) (declare (ignore _high)) low))))
      (is (= 2 attempt))
      (is (= sw4rm-sdk::+validation-error+ (getf response :rejection-code)))
      (is (search "Redirect loop detected"
                  (getf response :rejection-reason))))))

(test handoff-delegate-to-swarm-overloaded-retries-and-deducts-budget
  "delegate-to-swarm should retry OVERLOADED responses and deduct elapsed + sleep wall-time."
  (let ((attempt 0)
        (seen-wall-time '())
        (slept-seconds '()))
    (let ((response
            (sw4rm-sdk::delegate-to-swarm
             (lambda (request)
               (incf attempt)
               (push (getf (getf request :budget) :wall-time-remaining-ms)
                     seen-wall-time)
               (if (= attempt 1)
                   (list :accepted nil
                         :status :rejected
                         :rejection-code sw4rm-sdk::+overloaded+
                         :retry-after-ms 50)
                   (list :accepted t
                         :status :accepted)))
             :request-id "delegate-overloaded-retry"
             :from-agent "agent-a"
             :to-agent "agent-b"
             :reason "delegation-needed"
             :budget '(:deadline-epoch-ms 100000
                       :wall-time-remaining-ms 200)
             :delegation-policy '(:max-retries-on-overloaded 3)
             :now-ms-fn (%make-now-ms-fn '(1000 1010 1010 1060 1060 1070))
             :sleep-seconds-fn
             (lambda (seconds)
               (push seconds slept-seconds)
               nil)
             :rand-uniform-fn (lambda (low _high) (declare (ignore _high)) low))))
      (setf seen-wall-time (nreverse seen-wall-time))
      (setf slept-seconds (nreverse slept-seconds))
      (is (= 2 attempt))
      (is (eq t (getf response :accepted)))
      (is (= 2 (length seen-wall-time)))
      (is (= 200 (first seen-wall-time)))
      (is (= 140 (second seen-wall-time)))
      (is (= 1 (length slept-seconds)))
      (is (< (abs (- (first slept-seconds) 0.05d0)) 0.0001d0)))))

(test handoff-delegate-to-swarm-fails-fast-on-post-attempt-budget-exhaustion
  "delegate-to-swarm should return ACK_TIMEOUT when budget exhausts immediately after an attempt."
  (let ((attempt 0))
    (let ((response
            (sw4rm-sdk::delegate-to-swarm
             (lambda (_request)
               (declare (ignore _request))
               (incf attempt)
               (list :accepted nil
                     :status :rejected
                     :rejection-code sw4rm-sdk::+overloaded+
                     :retry-after-ms 10))
             :request-id "delegate-budget-exhausted-after-attempt"
             :from-agent "agent-a"
             :to-agent "agent-b"
             :reason "delegation-needed"
             :budget '(:deadline-epoch-ms 100000
                       :wall-time-remaining-ms 20)
             :delegation-policy '(:max-retries-on-overloaded 3)
             :now-ms-fn (%make-now-ms-fn '(2000 2025))
             :sleep-seconds-fn (lambda (_seconds) (declare (ignore _seconds)) nil)
             :rand-uniform-fn (lambda (low _high) (declare (ignore _high)) low))))
      (is (= 1 attempt))
      (is (= sw4rm-sdk::+ack-timeout+ (getf response :rejection-code)))
      (is (string= "Delegation deadline exhausted before handoff acceptance"
                   (getf response :rejection-reason))))))

(test handoff-complete-requires-accepted-status
  "complete-handoff should fail for non-accepted status and succeed after accept."
  (let ((c (%make-handoff-client)))
    (sw4rm-sdk::initiate-handoff c (%handoff-request :request-id "handoff-complete"))
    (signals sw4rm-sdk::rpc-error
      (sw4rm-sdk::complete-handoff c "handoff-complete"))
    (sw4rm-sdk::accept-handoff c "handoff-complete")
    (let ((response (sw4rm-sdk::complete-handoff c "handoff-complete")))
      (is (eq :completed (getf response :status))))))

(test handoff-cancel-delegation-cascade-and-grace-checks
  "Cancellation helper should cascade to children and enforce grace-period rules."
  (let ((c (%make-handoff-client)))
    (is (sw4rm-sdk::register-child-delegation c "parent-corr" "child-corr"))
    (let ((cancel-response
            (sw4rm-sdk::cancel-delegation
             c
             '(:correlation-id "parent-corr"
               :reason "abort"
               :grace-period-ms 10))))
      (is (eq t (getf cancel-response :acknowledged))))

    (is (sw4rm-sdk::cancelled-delegation-p c "parent-corr"))
    (is (sw4rm-sdk::cancelled-delegation-p c "child-corr"))

    (let* ((flags (sw4rm-sdk::handoff-client-cancellation-flags c))
           (parent (gethash "parent-corr" flags))
           (cancel-time-ms (getf parent :cancel-time-ms))
           (grace-period-ms (getf parent :grace-period-ms))
           (before-expiry (+ cancel-time-ms (1- grace-period-ms)))
           (at-expiry (+ cancel-time-ms grace-period-ms)))
      (is (>= grace-period-ms sw4rm-sdk::+min-cancel-grace-period-ms+))
      (is (not (sw4rm-sdk::cancellation-grace-expired-p c "parent-corr" before-expiry)))
      (is (sw4rm-sdk::cancellation-grace-expired-p c "parent-corr" at-expiry))
      (is (= sw4rm-sdk::+error-code-unspecified+
             (sw4rm-sdk::forced-preemption-error-code c "parent-corr" before-expiry)))
      (is (= sw4rm-sdk::+forced-preemption+
             (sw4rm-sdk::forced-preemption-error-code c "parent-corr" at-expiry)))
      (let ((forced (sw4rm-sdk::collect-forced-preemptions
                     c
                     '("parent-corr" "child-corr")
                     at-expiry)))
        (is (= 2 (length forced)))
        (is (member "parent-corr" forced :test #'string=))
        (is (member "child-corr" forced :test #'string=))))))

(test handoff-cancellation-shared-conformance-vectors
  "cancel-delegation should execute shared SW4-004 cross-SDK vectors."
  (dolist (vector (%load-shared-cancellation-vectors))
    (let* ((request (%json-object-get vector "request"))
           (expected (%json-object-get vector "expected"))
           (c (%make-handoff-client)))
      (dolist (child-link (%json-array->list (%json-object-get vector "children")))
        (sw4rm-sdk::register-child-delegation
         c
         (%json-object-get child-link "parent")
         (%json-object-get child-link "child")))

      (let ((response
              (sw4rm-sdk::cancel-delegation
               c
               (list :correlation-id (%json-object-get request "correlation_id")
                     :reason (%json-object-get request "reason")
                     :grace-period-ms (%json-object-get request "grace_period_ms")))))
        (is (eql (not (null (%json-object-get expected "acknowledged")))
                 (not (null (getf response :acknowledged)))))

        (let* ((flags (sw4rm-sdk::handoff-client-cancellation-flags c))
               (root-id (%json-object-get request "correlation_id"))
               (root-flag (gethash root-id flags)))
          (is (not (null root-flag)))
          (is (= (%json-object-get expected "effective_grace_period_ms")
                 (getf root-flag :grace-period-ms)))

          (dolist (correlation-id (%json-array->list (%json-object-get expected "cancelled")))
            (is (sw4rm-sdk::cancelled-delegation-p c correlation-id)))

          ;; Negative assertions: correlations outside the direct-children
          ;; cascade must remain active (R21).
          (dolist (correlation-id (%json-array->list (%json-object-get expected "not_cancelled" '())))
            (is (not (sw4rm-sdk::cancelled-delegation-p c correlation-id))))

          (dolist (check (%json-array->list (%json-object-get expected "grace_expiry_checks")))
            (let* ((correlation-id (%json-object-get check "correlation_id"))
                   (offset-ms (%json-object-get check "offset_ms" 0))
                   (flag (gethash correlation-id flags)))
              (is (not (null flag)))
              (when flag
                (let ((check-now (+ (getf flag :cancel-time-ms)
                                    (getf flag :grace-period-ms)
                                    offset-ms)))
                  (is (eql (not (null (%json-object-get check "expired")))
                           (not (null (sw4rm-sdk::cancellation-grace-expired-p
                                       c
                                       correlation-id
                                       check-now)))))))))

          (dolist (check (%json-array->list (%json-object-get expected "forced_preemption_checks")))
            (let* ((correlation-id (%json-object-get check "correlation_id"))
                   (offset-ms (%json-object-get check "offset_ms" 0))
                   (flag (gethash correlation-id flags)))
              (is (not (null flag)))
              (when flag
                (let ((check-now (+ (getf flag :cancel-time-ms)
                                    (getf flag :grace-period-ms)
                                    offset-ms)))
                  (is (= (%cancellation-code-from-vector-name (%json-object-get check "error_code"))
                         (sw4rm-sdk::forced-preemption-error-code c correlation-id check-now)))))))

          (let ((collect (%json-object-get expected "collect_forced")))
            (when collect
              (let* ((offset-ms (%json-object-get collect "offset_ms" 0))
                     (collect-now (+ (getf root-flag :cancel-time-ms)
                                     (getf root-flag :grace-period-ms)
                                     offset-ms))
                     (active (%json-array->list (%json-object-get collect "active_correlations")))
                     (expected-forced (sort (copy-list (%json-array->list
                                                        (%json-object-get collect "expected")))
                                            #'string<))
                     (forced (sort (copy-list (sw4rm-sdk::collect-forced-preemptions
                                               c active collect-now))
                                   #'string<)))
                (is (equal expected-forced forced))))))))))

(test handoff-status-for-missing-id-is-nil
  "get-handoff-status should return NIL when handoff does not exist."
  (let ((c (%make-handoff-client)))
    (is (null (sw4rm-sdk::get-handoff-status c "missing-id")))))

;; -- workflow-client ------------------------------------------------------

(test workflow-client-creation
  "Creating a workflow-client should succeed."
  (let ((c (make-instance 'sw4rm-sdk::workflow-client
                           :address "localhost:50071")))
    (is (typep c 'sw4rm-sdk::workflow-client))
    (is (typep c 'sw4rm-sdk::base-client))))

;; These tests exercise the unavailable-backend path explicitly. Native RPC
;; behavior is verified separately by protocol-client-suite against Python.
(test workflow-submit-dag-signals-rpc-error
  "submit-dag must signal rpc-error with UNIMPLEMENTED code."
  (let ((c (make-instance 'sw4rm-sdk::workflow-client
                           :address "unused" :channel "unavailable-backend")))
    (handler-case
        (progn
          (sw4rm-sdk::submit-dag c '(:workflow-id "wf-1" :name "test"))
          (fail "Expected rpc-error to be signaled"))
      (sw4rm-sdk::rpc-error (e)
        (is (string= "UNIMPLEMENTED" (sw4rm-sdk::rpc-error-status-code e)))))))

(test workflow-get-status-signals-rpc-error
  "get-workflow-status must signal rpc-error with UNIMPLEMENTED code."
  (let ((c (make-instance 'sw4rm-sdk::workflow-client
                           :address "unused" :channel "unavailable-backend")))
    (handler-case
        (progn
          (sw4rm-sdk::get-workflow-status c "wf-1")
          (fail "Expected rpc-error to be signaled"))
      (sw4rm-sdk::rpc-error (e)
        (is (string= "UNIMPLEMENTED" (sw4rm-sdk::rpc-error-status-code e)))))))

(test workflow-cancel-signals-rpc-error
  "cancel-workflow must signal rpc-error with UNIMPLEMENTED code."
  (let ((c (make-instance 'sw4rm-sdk::workflow-client
                           :address "unused" :channel "unavailable-backend")))
    (handler-case
        (progn
          (sw4rm-sdk::cancel-workflow c "wf-1" "abort")
          (fail "Expected rpc-error to be signaled"))
      (sw4rm-sdk::rpc-error (e)
        (is (string= "UNIMPLEMENTED" (sw4rm-sdk::rpc-error-status-code e)))))))

(test workflow-resume-signals-rpc-error
  "resume-workflow must signal rpc-error with UNIMPLEMENTED code."
  (let ((c (make-instance 'sw4rm-sdk::workflow-client
                           :address "unused" :channel "unavailable-backend")))
    (handler-case
        (progn
          (sw4rm-sdk::resume-workflow c "wf-1" "node-1")
          (fail "Expected rpc-error to be signaled"))
      (sw4rm-sdk::rpc-error (e)
        (is (string= "UNIMPLEMENTED" (sw4rm-sdk::rpc-error-status-code e)))))))

(test workflow-list-signals-rpc-error
  "list-workflows must signal rpc-error with UNIMPLEMENTED code."
  (let ((c (make-instance 'sw4rm-sdk::workflow-client
                           :address "unused" :channel "unavailable-backend")))
    (handler-case
        (progn
          (sw4rm-sdk::list-workflows c :status :running)
          (fail "Expected rpc-error to be signaled"))
      (sw4rm-sdk::rpc-error (e)
        (is (string= "UNIMPLEMENTED" (sw4rm-sdk::rpc-error-status-code e)))))))


;;; =======================================================================
;;;  6. Error Condition Hierarchy
;;; =======================================================================

(def-suite errors-suite :description "Error condition hierarchy tests"
  :in sw4rm-suite)
(in-suite errors-suite)

(test sw4rm-error-is-error
  "sw4rm-error must be a subtype of CL:ERROR."
  (is (subtypep 'sw4rm-sdk::sw4rm-error 'error)))

(test validation-error-inherits-sw4rm-error
  "validation-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::validation-error 'sw4rm-sdk::sw4rm-error)))

(test state-transition-error-inherits-sw4rm-error
  "state-transition-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::state-transition-error 'sw4rm-sdk::sw4rm-error)))

(test timeout-error-inherits-sw4rm-error
  "timeout-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::timeout-error 'sw4rm-sdk::sw4rm-error)))

(test buffer-full-error-inherits-sw4rm-error
  "buffer-full-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::buffer-full-error 'sw4rm-sdk::sw4rm-error)))

(test negotiation-error-inherits-sw4rm-error
  "negotiation-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::negotiation-error 'sw4rm-sdk::sw4rm-error)))

(test worktree-error-inherits-sw4rm-error
  "worktree-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::worktree-error 'sw4rm-sdk::sw4rm-error)))

(test duplicate-detected-error-inherits-sw4rm-error
  "duplicate-detected-error must inherit from sw4rm-error."
  (is (subtypep 'sw4rm-sdk::duplicate-detected-error 'sw4rm-sdk::sw4rm-error)))

(test validation-error-construction
  "Constructing a validation-error should store field and constraint."
  (let ((e (make-condition 'sw4rm-sdk::validation-error
                           :message "bad field"
                           :field "agent-id"
                           :constraint "must be non-empty")))
    (is (string= "bad field" (sw4rm-sdk::sw4rm-error-message e)))
    (is (string= "agent-id" (sw4rm-sdk::validation-error-field e)))
    (is (string= "must be non-empty" (sw4rm-sdk::validation-error-constraint e)))
    (is (= sw4rm-sdk::+validation-error+ (sw4rm-sdk::sw4rm-error-error-code e)))))

(test timeout-error-construction
  "Constructing a timeout-error should store operation and timeout-ms."
  (let ((e (make-condition 'sw4rm-sdk::timeout-error
                           :message "timed out"
                           :operation "send-message"
                           :timeout-ms 10000)))
    (is (string= "send-message" (sw4rm-sdk::timeout-error-operation e)))
    (is (= 10000 (sw4rm-sdk::timeout-error-timeout-ms e)))
    (is (= sw4rm-sdk::+ack-timeout+ (sw4rm-sdk::sw4rm-error-error-code e)))))


;;; =======================================================================
;;;  Done. Switch back to top-level suite for runner convenience.
;;; =======================================================================

(in-suite sw4rm-suite)

;;; =======================================================================
;;;  14. Transport boundary repairs (R18-R20)
;;; =======================================================================

(def-suite transport-repairs-suite :description "Native transport repair regressions"
  :in sw4rm-suite)
(in-suite transport-repairs-suite)

(test make-metadata-uses-string-keys
  "make-metadata emits lowercase string keys; octet values need -bin (R19)."
  (let ((client (make-instance 'sw4rm-sdk::registry-client :address "unused")))
    (is (equal '(("correlation-id" . "wf-1") ("agent-id" . "agent-1"))
               (sw4rm-sdk::make-metadata client :correlation-id "wf-1" :agent-id "agent-1")))
    (is (equal '(("x-trace-id" . "Abc"))
               (sw4rm-sdk::make-metadata client "X-Trace-Id" "Abc")))
    (let ((octets (make-array 3 :element-type '(unsigned-byte 8)
                                  :initial-contents '(1 2 3))))
      ;; -bin suffixed keys carry octet values.
      (is (equalp (list (cons "trace-bin" octets))
                  (sw4rm-sdk::make-metadata client :trace-bin octets)))
      ;; Octet values without -bin are rejected loudly.
      (signals error (sw4rm-sdk::make-metadata client :trace octets)))))

(test concurrent-first-connect-shares-one-channel
  "Concurrent first connects serialize; no native channel leaks (R18)."
  (let ((creations 0) (disposals 0)
        (counter-lock (bordeaux-threads:make-lock "test-counters"))
        (saved-available *grpc-available*)
        (client (make-instance 'sw4rm-sdk::registry-client :address "unused")))
    (with-stubs ((sw4rm-sdk::make-grpc-channel
                  (lambda (&rest args)
                    (declare (ignore args))
                    (bordeaux-threads:with-lock-held (counter-lock) (incf creations))
                    ;; Give the other threads time to arrive.
                    (sleep 0.05)
                    (make-instance 'sw4rm-sdk:grpc-channel
                                   :raw-channel :fake :target "fake:1")))
                 (sw4rm-sdk::destroy-grpc-channel
                  (lambda (channel)
                    (declare (ignore channel))
                    (bordeaux-threads:with-lock-held (counter-lock) (incf disposals)))))
      (unwind-protect
           (progn
             ;; New threads see the global value, not a dynamic binding.
             (setf *grpc-available* t)
             (mapc #'bordeaux-threads:join-thread
                   (loop repeat 8
                         collect (bordeaux-threads:make-thread
                                  (lambda () (sw4rm-sdk::ensure-connected client))))))
        (setf *grpc-available* saved-available)))
    ;; Exactly one channel was created and every caller shares it.
    (is (= 1 creations))
    (is (typep (sw4rm-sdk::client-channel client) 'sw4rm-sdk:grpc-channel))
    (is (= 0 disposals))))

(test failed-channel-construction-undoes-initialization
  "Each failing step releases what was made and balances grpc_init."
  (let ((calls nil) (saved-available *grpc-available*))
    (flet ((recorder (name &optional (result (constantly nil)))
             (lambda (&rest args)
               (declare (ignore args))
               (push name calls)
               (funcall result))))
      (unwind-protect
           (progn
             (setf *grpc-available* t)
             (with-stubs ((sw4rm-sdk::grpc-init (recorder :init))
                          (sw4rm-sdk::grpc-shutdown (recorder :shutdown))
                          (sw4rm-sdk::grpc-channel-destroy (recorder :destroy))
                          (sw4rm-sdk::grpc-channel-create
                           (recorder :create (lambda () (error "no channel"))))
                          (sw4rm-sdk::grpc-cq-create
                           (recorder :queue (lambda () (error "no queue")))))
               (signals error (sw4rm-sdk::make-grpc-channel "localhost:1"))
               (is (equal '(:init :create :shutdown) (reverse calls)))
               (setf calls nil
                     (symbol-function 'sw4rm-sdk::grpc-channel-create)
                     (recorder :create (lambda () (values (cffi:make-pointer 8) nil))))
               (signals error (sw4rm-sdk::make-grpc-channel "localhost:1"))
               (is (equal '(:init :create :queue :destroy :shutdown) (reverse calls)))))
        (setf *grpc-available* saved-available)))))

(test insecure-channel-needs-constructor-and-credentials
  "A missing symbol or NULL credentials is an error, not a native crash."
  (let ((native-calls nil) (saved-available *grpc-available*))
    (unwind-protect
         (progn
           (setf *grpc-available* t)
           (with-stubs ((sw4rm-sdk::grpc-channel-create-supported-p (constantly nil))
                        (sw4rm-sdk::%grpc-insecure-credentials-create
                         (lambda () (push :credentials native-calls) (cffi:null-pointer)))
                        (sw4rm-sdk::%grpc-channel-create
                         (lambda (&rest args)
                           (declare (ignore args))
                           (push :channel native-calls)
                           (cffi:null-pointer)))
                        (sw4rm-sdk::%grpc-channel-credentials-release
                         (lambda (credentials)
                           (declare (ignore credentials))
                           (push :release native-calls))))
             (signals error (sw4rm-sdk::grpc-channel-create "localhost:1"))
             (is (null native-calls))
             (setf (symbol-function 'sw4rm-sdk::grpc-channel-create-supported-p)
                   (constantly t))
             (signals error (sw4rm-sdk::grpc-channel-create "localhost:1"))
             (is (equal '(:credentials) native-calls))))
      (setf *grpc-available* saved-available))))

(test empty-status-details-fall-back-to-the-method
  (dolist (status '(4 14 13))
    (dolist (details '("" nil))
      (handler-case
          (progn (sw4rm-sdk::signal-grpc-status status "/service/Method" details)
                 (fail "Status ~D was not signaled" status))
        (sw4rm-sdk:rpc-error (condition)
          (is (string= "/service/Method" (sw4rm-sdk::rpc-error-details condition))))))
    (handler-case (sw4rm-sdk::signal-grpc-status status "/service/Method" "why")
      (sw4rm-sdk:rpc-error (condition)
        (is (string= "why" (sw4rm-sdk::rpc-error-details condition)))))))

;;; =======================================================================
;;;  7. Secrets Backend permissions
;;; =======================================================================
;;;
;;; File-backend secrets are plaintext on disk, so the write path must
;;; enforce 0600 and load must tighten pre-existing permissive files
;;; (security finding 3 / R31).

(in-suite sw4rm-suite)

#+sbcl
(defun %secret-file-mode (path)
  "Return the permission bits of PATH (POSIX mode masked to rwxrwxrwx)."
  (logand #o777 (sb-posix:stat-mode (sb-posix:stat (namestring path)))))

#-sbcl
(test secrets-are-not-written-without-private-permissions
  (uiop:with-temporary-file (:pathname path)
    (delete-file path)
    (signals secret-backend-error (set-secret (make-file-backend path) "k" "v"))
    (is (not (probe-file path)))))

#+sbcl
(test private-file-is-created-0600
  "The mode is set when the file is created, whatever the umask."
  (let ((path (uiop:with-temporary-file (:pathname path) path))
        (umask (sb-posix:umask 0)))
    (unwind-protect
         (let ((stream (sw4rm-sdk::%create-private-file path)))
           (is (= #o600 (%secret-file-mode path)))
           (close stream)
           (is (null (sw4rm-sdk::%create-private-file path))
               "an existing file is never reused"))
      (sb-posix:umask umask)
      (uiop:delete-file-if-exists path))))

#+sbcl
(test secret-file-is-written-0600
  "A freshly written secret file must be 0600, not umask-derived."
  (let* ((path (merge-pathnames
                (format nil "sw4rm-secrets-write-~A-~A.json"
                        (get-universal-time) (random 1000000))
                #p"/tmp/"))
         (backend (make-file-backend path)))
    (unwind-protect
         (progn
           (set-secret backend "k" "v")
           (is (= #o600 (%secret-file-mode path))
               "secret file permissions are 0600"))
      (when (probe-file path)
        (delete-file path)))))

#+sbcl
(test existing-permissive-secret-file-is-tightened-on-load
  "Loading a permissive secret file must tighten it to 0600."
  (let* ((path (merge-pathnames
                (format nil "sw4rm-secrets-load-~A-~A.json"
                        (get-universal-time) (random 1000000))
                #p"/tmp/"))
         (backend (make-file-backend path)))
    (unwind-protect
         (progn
           (set-secret backend "k" "v")
           ;; Simulate an old deployment's umask-derived permissions.
           (sb-posix:chmod (namestring path) #o644)
           (is (= #o644 (%secret-file-mode path))
               "sanity: the file really is permissive before the reload")
           (let ((reloaded (make-file-backend path)))
             (get-secret reloaded "k"))
           (is (= #o600 (%secret-file-mode path))
               "load tightens an existing permissive file"))
      (when (probe-file path)
        (delete-file path)))))

(test damaged-secret-file-is-refused-and-left-alone
  "Loading a damaged file as empty would erase it on the next write."
  (uiop:with-temporary-file (:pathname path :stream stream :type "json")
    (write-string "[{\"key\":\"k\",\"val" stream)
    (finish-output stream)
    (signals secret-backend-error (make-file-backend path))
    (is (string= "[{\"key\":\"k\",\"val" (uiop:read-file-string path)))))

#+sbcl
(test secret-file-without-an-extension-keeps-its-name
  "Replacing the file must not rename it or leave a temporary copy."
  (let* ((directory (uiop:ensure-directory-pathname
                     (format nil "/tmp/sw4rm-secrets-~A-~A/"
                             (get-universal-time) (random 1000000))))
         (path (merge-pathnames "credentials" directory)))
    (unwind-protect
         (progn
           (set-secret (make-file-backend path) "k" "v")
           (set-secret (make-file-backend path) "k" "w")
           (is (equal "w" (get-secret (make-file-backend path) "k")))
           (is (= 1 (length (%data-files directory)))))
      (uiop:delete-directory-tree directory :validate t :if-does-not-exist :ignore))))


;;; =======================================================================
;;;  8. Audit proofs
;;; =======================================================================

(def-suite audit-suite :description "Audit proofs" :in sw4rm-suite)
(in-suite audit-suite)

(defparameter *audit-test-key* (babel:string-to-octets "0123456789abcdef0123456789abcdef"))

(defparameter *audit-changes*
  '((:message-id "other") (:idempotency-token "other") (:producer-id "other")
    (:correlation-id "other") (:parent-correlation-id "other")
    (:sequence-number 99) (:retry-count 99) (:message-type 1)
    (:content-type "other") (:content-length 99) (:repo-id "other")
    (:worktree-id "other") (:hlc-timestamp "other") (:ttl-ms 99)
    (:timestamp nil) (:timestamp (:seconds 6 :nanos 6))
    (:timestamp (:seconds 5 :nanos 7)) (:payload #(9 9)))
  "A different value for every envelope field that a proof covers.")

(defun %audit-envelope ()
  (make-envelope :producer-id "agent-1" :message-type 2
                 :payload (coerce #(0 255 65) '(vector (unsigned-byte 8)))
                 :parent-correlation-id "parent" :repo-id "repo" :worktree-id "tree"
                 :timestamp '(:seconds 5 :nanos 6)))

(defun %with-field (envelope field value)
  "A copy of ENVELOPE in which FIELD is VALUE."
  (let ((copy (copy-list envelope)))
    (setf (getf copy field) value)
    copy))

(defun %with-slot (proof slot value)
  "A copy of PROOF in which SLOT is VALUE."
  (let ((copy (copy-structure proof)))
    (setf (slot-value copy (find-symbol (symbol-name slot) :sw4rm-sdk)) value)
    copy))

(defun %both-kinds (envelope)
  "Each kind of proof for ENVELOPE, paired with the function that checks it."
  (list (cons (create-simple-proof envelope :actor-id "agent-2" :action :receive)
              #'verify-audit-proof)
        (cons (create-keyed-proof envelope *audit-test-key*
                                  :actor-id "agent-2" :action :receive)
              (lambda (proof envelope)
                (verify-keyed-proof proof envelope *audit-test-key*)))))

(defun %audit-vector-envelope (fields)
  (loop for (field . kind) in '((:message-id) (:idempotency-token) (:producer-id)
                                (:correlation-id) (:parent-correlation-id)
                                (:content-type) (:repo-id) (:worktree-id) (:hlc-timestamp)
                                (:sequence-number . :integer) (:retry-count . :integer)
                                (:message-type . :integer) (:content-length . :integer)
                                (:ttl-ms . :integer) (:timestamp . :timestamp)
                                (:payload . :payload))
        for name = (if (eq kind :payload)
                       "payload_hex"
                       (substitute #\_ #\- (string-downcase (symbol-name field))))
        for value = (%json-object-get fields name)
        when value
          append (list field
                       (ecase kind
                         ((nil) value)
                         (:integer (parse-integer value))
                         (:payload (ironclad:hex-string-to-byte-array value))
                         (:timestamp
                          (list :seconds (parse-integer (%json-object-get value "seconds"))
                                :nanos (parse-integer (%json-object-get value "nanos"))))))))

(test timestamp-presence-survives-every-decoder
  "A missing timestamp and a zero one are different messages."
  (let* ((missing (loop for (key value) on (%audit-envelope) by #'cddr
                        unless (eq key :timestamp) append (list key value)))
         (zero (%with-field missing :timestamp '(:seconds 0 :nanos 0))))
    (loop for (envelope other) in (list (list missing zero) (list zero missing))
          for wire = (encode-envelope envelope)
          do (dolist (received (list (decode-envelope wire)
                                     (decode-protocol-message "sw4rm.common.Envelope" wire)))
               (is (equalp wire (encode-envelope received)))
               (loop for (proof . verify) in (%both-kinds envelope)
                     do (is (funcall verify proof received)))
               (loop for (proof . verify) in (%both-kinds other)
                     do (is (not (funcall verify proof received))))))))

(test audit-shared-vectors
  (let ((vectors
          (with-open-file (stream (merge-pathnames
                                   #P"../../tests/conformance_vectors/audit_proof_vectors.json"
                                   (asdf:system-source-directory :sw4rm-sdk))
                                  :external-format :utf-8)
            ;; By default CL-JSON would turn "sha256" into "sha-256".
            (let ((json:*json-identifier-name-to-lisp* #'identity))
              (%json-array->list (%json-object-get (json:decode-json stream) "vectors"))))))
    (is (plusp (length vectors)))
    (dolist (vector vectors)
      (flet ((value (name) (%json-object-get vector name)))
        (let ((envelope (%audit-vector-envelope (value "envelope")))
              (id (value "id")))
          (flet ((proof (type data)
                   (make-audit-proof :proof-type type :proof-data data
                                     :proof-id (value "proof_id")
                                     :actor-id (value "actor_id")
                                     :action (value "action")
                                     :created-at (value "created_at"))))
            (is (string= (value "envelope_sha256") (compute-envelope-hash envelope))
                "Envelope hash differs for ~A" id)
            (is (verify-audit-proof (proof :sha256-hash (value "simple_hash")) envelope)
                "Simple proof differs for ~A" id)
            (is (verify-keyed-proof (proof :hmac-sha256 (value "hmac_sha256")) envelope
                                    (ironclad:hex-string-to-byte-array (value "key_hex")))
                "Keyed proof differs for ~A" id)))))))

(test audit-changes-name-every-wire-field
  (is (null (set-exclusive-or
             (cons :state (mapcar #'first *audit-changes*))
             (mapcar #'first (sw4rm-sdk::protocol-message-fields "sw4rm.common.Envelope"))))))

(test audit-proof-covers-the-envelope
  (let ((envelope (%audit-envelope)))
    (loop for (proof . verify) in (%both-kinds envelope)
          do (is (funcall verify proof envelope))
             (loop for (field value) in *audit-changes*
                   do (is (not (funcall verify proof (%with-field envelope field value)))
                          "~A missed a change to ~A" (audit-proof-proof-type proof) field))
             (loop for (field value) in '((:state 5) (:audit-proof #(1)) (:audit-policy-id "other")
                                          (:effective-policy-id "other"))
                   do (is (funcall verify proof (%with-field envelope field value))
                          "~A must not cover ~A" (audit-proof-proof-type proof) field)))))

(test audit-proof-covers-its-own-details
  (let ((envelope (%audit-envelope)))
    (loop for (proof . verify) in (%both-kinds envelope)
          do (loop for (slot value)
                     in `((:proof-id "other") (:actor-id "other") (:action "send")
                          (:created-at ,(1+ (audit-proof-created-at proof)))
                          (:proof-data ,(make-string 64 :initial-element #\0)))
                   do (is (not (funcall verify (%with-slot proof slot value) envelope))
                          "~A missed a change to ~A" (audit-proof-proof-type proof) slot)))))

(test audit-bad-proof-data-is-rejected
  (let* ((envelope (%audit-envelope))
         (octets (make-array 32 :element-type '(unsigned-byte 8) :initial-element 7)))
    (loop for (proof . verify) in (%both-kinds envelope)
          do (is (not (funcall verify proof (%audit-envelope))))
             (dolist (data (list octets (ironclad:byte-array-to-hex-string octets)
                                 (subseq (audit-proof-proof-data proof) 0 62) "" nil))
               (is (not (funcall verify (%with-slot proof :proof-data data) envelope))
                   "~A accepted ~S" (audit-proof-proof-type proof) data)))))

(test audit-wrong-proof-type-is-rejected
  (let* ((envelope (%audit-envelope))
         (kinds (%both-kinds envelope))
         (simple (car (first kinds)))
         (keyed (car (second kinds)))
         (plain-auditor (make-instance 'in-memory-auditor))
         (keyed-auditor (make-instance 'in-memory-auditor :key *audit-test-key*))
         (no-op (make-instance 'no-op-auditor)))
    (dolist (bad (list (create-proof no-op envelope nil)
                       (%with-slot simple :proof-type :other)
                       (%with-slot keyed :proof-type :other)
                       (%with-slot simple :proof-type nil)))
      (is (not (verify-audit-proof bad envelope)))
      (is (not (verify-keyed-proof bad envelope *audit-test-key*)))
      (is (not (verify-proof plain-auditor bad envelope)))
      (is (not (verify-proof keyed-auditor bad envelope)))
      (is (verify-proof no-op bad envelope)))
    (is (not (verify-audit-proof keyed envelope)))
    (is (not (verify-keyed-proof simple envelope *audit-test-key*)))
    (is (not (verify-audit-proof (%with-slot keyed :proof-type :sha256-hash) envelope)))
    (is (not (verify-keyed-proof (%with-slot simple :proof-type :hmac-sha256)
                                 envelope *audit-test-key*)))))

(test audit-wrong-or-empty-key
  (let* ((envelope (%audit-envelope))
         (proof (create-keyed-proof envelope *audit-test-key*)))
    (is (not (verify-keyed-proof proof envelope (babel:string-to-octets "wrong"))))
    (dolist (key '(#() nil))
      (signals validation-error (create-keyed-proof envelope key))
      (signals validation-error (verify-keyed-proof proof envelope key)))
    (signals validation-error
      (create-proof (make-instance 'in-memory-auditor :key #()) envelope nil))))

(test audit-in-memory-auditor
  (let* ((envelope (%audit-envelope))
         (plain (make-instance 'in-memory-auditor))
         (keyed (make-instance 'in-memory-auditor :key *audit-test-key* :actor-id "agent-2"))
         (simple-proof (create-proof plain envelope nil))
         (keyed-proof (create-proof keyed envelope nil :action :receive)))
    (is (eq :sha256-hash (audit-proof-proof-type simple-proof)))
    (is (string= "agent-1" (audit-proof-actor-id simple-proof)))
    (is (verify-proof plain simple-proof envelope))
    (is (not (verify-proof plain simple-proof (%audit-envelope))))
    (is (not (verify-proof plain keyed-proof envelope)))
    (is (eq :hmac-sha256 (audit-proof-proof-type keyed-proof)))
    (is (string= "agent-2" (audit-proof-actor-id keyed-proof)))
    (is (verify-proof keyed keyed-proof envelope))
    (is (not (verify-proof keyed simple-proof envelope)))
    (is (verify-proof keyed (%with-slot keyed-proof :action "receive") envelope))
    (is (not (verify-proof keyed (%with-slot keyed-proof :action :send) envelope)))
    (let ((record (create-audit-record :envelope-id "e1" :action :send :proof simple-proof)))
      (is (stringp (record-audit plain record)))
      (is (equal (list record) (query-records plain :envelope-id "e1")))
      (is (null (query-records plain :action :receive))))))

(test audit-received-envelope-verifies
  "Every shape in which the SDK hands over a received envelope."
  (let* ((envelope (%audit-envelope))
         (wire (encode-envelope envelope))
         (item (encode-protocol-message
                "sw4rm.router.StreamItem"
                (list :msg (decode-protocol-message "sw4rm.common.Envelope" wire) :seq 3))))
    (loop for (proof . verify) in (%both-kinds envelope)
          do (is (funcall verify proof (decode-envelope wire)))
             (is (funcall verify proof (decode-protocol-message "sw4rm.common.Envelope" wire)))
             (is (funcall verify proof (sw4rm-sdk::decode-stream-item item))))))

(test audit-unknown-envelope-field-is-an-error
  (let ((envelope (list* :typo 1 (%audit-envelope))))
    (signals validation-error (compute-envelope-hash envelope))
    (signals validation-error (create-simple-proof envelope))))

;;; =======================================================================
;;;  Policy file store
;;; =======================================================================

(def-suite policy-store-suite :description "Policies kept in a JSON file"
  :in sw4rm-suite)
(in-suite policy-store-suite)

(defmacro with-policy-file ((path) &body body)
  "Run BODY with PATH naming a file, not created yet, in a directory of its own."
  `(let* ((directory (uiop:ensure-directory-pathname
                      (merge-pathnames (format nil "sw4rm-policy-~36R" (random (expt 36 12)
                                                                               (make-random-state t)))
                                       (uiop:temporary-directory))))
          (,path (merge-pathnames "policies.json" directory)))
     (ensure-directories-exist ,path)
     (unwind-protect (progn ,@body)
       (uiop:delete-directory-tree directory :validate t))))

(test policies-survive-a-restart
  (with-policy-file (path)
    (let ((store (make-json-file-policy-store path)))
      (dolist (id '("a" "b"))
        (is (string= id (set-policy
                         store (create-policy :policy-id id :name "first")))))
      (is-true (delete-policy store "b")))
    (let ((store (make-json-file-policy-store path)))
      (is (string= "first" (policy-name (get-policy store "a"))))
      (is (null (get-policy store "b"))))))

(test a-policy-gets-its-id-under-the-lock
  "Two threads that save the same new policy must not each give it an ID."
  (with-policy-file (path)
    (let ((store (make-json-file-policy-store path))
          (policy (create-policy :name "p"))
          (thread nil))
      (setf (sw4rm-sdk::policy-policy-id policy) nil)
      (bt:with-lock-held ((sw4rm-sdk::store-lock store))
        (setf thread (bt:make-thread (lambda () (set-policy store policy))))
        (sleep 0.2)
        (is (null (sw4rm-sdk::policy-policy-id policy))))
      (is (equal (bt:join-thread thread) (sw4rm-sdk::policy-policy-id policy))))))

(test damaged-policy-file-is-reported-and-left-alone
  (dolist (damaged '("" "[{\"policyId\":\"a\"" "[{\"name\":\"a\"}]" "[] trailing" "5" "[1]"))
    (with-policy-file (path)
      (with-open-file (stream path :direction :output)
        (write-string damaged stream))
      (signals policy-store-error
        (set-policy (make-json-file-policy-store path)
                               (create-policy :policy-id "b")))
      (is (string= damaged (uiop:read-file-string path))))))


;;; =======================================================================
;;;  Local state, configuration and errors
;;; =======================================================================

(in-suite sw4rm-suite)

(defmacro counting-warnings (&body body)
  "Return the number of warnings of BODY."
  (let ((count (gensym)))
    `(let ((,count 0))
       (handler-bind ((warning (lambda (w) (incf ,count) (muffle-warning w))))
         ,@body)
       ,count)))

(test the-first-final-ack-stays
  (let ((manager (make-ack-manager "a")))
    (flet ((stage () (sw4rm-sdk::ack-record-stage (ack-manager-get manager "m"))))
      (track-outgoing manager "m")
      (update-ack manager "m" +read+)
      (is (= 1 (counting-warnings (update-ack manager "m" +received+))))
      (is (= 1 (counting-warnings (update-ack manager "m" 42))))
      (is (= +read+ (stage)))
      (update-ack manager "m" +fulfilled+)
      (is (= 1 (counting-warnings (update-ack manager "m" +failed+ :error-code +internal-error+))))
      (is (= +fulfilled+ (stage)))
      (is (= +error-code-unspecified+
             (sw4rm-sdk::ack-record-error-code (ack-manager-get manager "m")))))))

(test a-message-without-an-ack-times-out
  (let ((manager (make-ack-manager "a")))
    (dolist (id '("silent" "slow"))
      (track-outgoing manager id)
      (decf (sw4rm-sdk::ack-record-timestamp-ms (ack-manager-get manager id)) 60000))
    (update-ack manager "slow" +received+)
    (is (= 2 (length (sw4rm-sdk::reconcile-stale manager))))
    (is (= +timed-out+ (sw4rm-sdk::ack-record-stage (ack-manager-get manager "silent"))))
    (is (= +ack-timeout+ (sw4rm-sdk::ack-record-error-code (ack-manager-get manager "silent"))))
    (is (= +received+ (sw4rm-sdk::ack-record-stage (ack-manager-get manager "slow"))))))

(test finished-ack-records-are-bounded
  (let ((manager (make-ack-manager "a")))
    (track-outgoing manager "open")
    (dotimes (i 25000)
      (track-outgoing manager (princ-to-string i))
      (update-ack manager (princ-to-string i) +fulfilled+))
    (is (<= (sw4rm-sdk::ack-manager-count manager) 10001))
    (is-true (ack-manager-get manager "24999"))
    (is-true (ack-manager-get manager "open"))))

(test refused-worktree-transitions-change-nothing
  (let ((machine (make-instance 'sw4rm-sdk::worktree-state-machine :switch-ttl 0)))
    (flet ((refused (function &rest arguments)
             (let ((before (list (sw4rm-sdk::worktree-state machine)
                                 (sw4rm-sdk::current-binding machine)
                                 (sw4rm-sdk::home-binding machine)
                                 (sw4rm-sdk::pending-switch machine))))
               (signals sw4rm-sdk::worktree-state-error (apply function machine arguments))
               (is (equal before (list (sw4rm-sdk::worktree-state machine)
                                       (sw4rm-sdk::current-binding machine)
                                       (sw4rm-sdk::home-binding machine)
                                       (sw4rm-sdk::pending-switch machine)))))))
      (refused 'sw4rm-sdk::request-switch "w2" "r" "b")
      (refused 'sw4rm-sdk::reject-switch-local)
      (sw4rm-sdk::bind-worktree machine "home" "r" "b")
      (refused 'sw4rm-sdk::bind-worktree "other" "r" "b")
      (sw4rm-sdk::request-switch machine "w2" "r" "b")
      (refused 'sw4rm-sdk::unbind-worktree)
      (sw4rm-sdk::approve-switch-local machine)
      (refused 'sw4rm-sdk::request-switch "w3" "r" "b"))
    ;; Spec section 16: when the time of a switch ends, the agent goes home.
    (is-true (sw4rm-sdk::check-ttl-expiry machine))
    (is (eq :bound-home (sw4rm-sdk::worktree-state machine)))
    (is (equal "home" (sw4rm-sdk::binding-info-worktree-id
                       (sw4rm-sdk::get-current-worktree machine))))))

(test unknown-agent-states-are-transition-errors
  (signals state-transition-error
    (sw4rm-sdk::transition-to (make-instance 'sw4rm-sdk::agent-state-machine) 0)))

(test votes-outside-their-range-are-refused
  (let ((store (make-instance 'sw4rm-sdk::in-memory-negotiation-room-store))
        (nan #+sbcl (sb-kernel:make-double-float -524288 0) #-sbcl "NaN"))
    (sw4rm-sdk::save-proposal store '(:artifact-id "a"))
    (loop for (score confidence) in `((-1 1) (10.1 1) (5 1.2) (5 -0.1) (,nan 1) (5 ,nan))
          for vote = (list :artifact-id "a" :critic-id "c" :score score :confidence confidence)
          do (signals validation-error (sw4rm-sdk::aggregate-votes (list vote)))
             (signals validation-error (sw4rm-sdk::add-vote store vote)))
    (is (= 10 (sw4rm-sdk::score-summary-mean
               (sw4rm-sdk::aggregate-votes '((:score 10 :confidence 0))))))))

(test descriptions-are-counted-in-words
  (let ((buffer (make-instance 'activity-buffer)))
    (signals error
      (upsert-activity buffer :task-id "t" :description (format nil "~{~A~%~}"
                                                                (loop repeat 201 collect "w"))))))

(test sequence-numbers-count-per-producer
  (flet ((next (producer)
           (getf (make-envelope :producer-id producer :message-type +data+) :sequence-number)))
    (is (equal '(1 2 1 3) (list (next "seq-a") (next "seq-a") (next "seq-b") (next "seq-a"))))))

(test envelopes-work-with-both-clients
  (let ((envelope (make-envelope :producer-id "a" :message-type +data+)))
    (is (plusp (length (encode-protocol-message "sw4rm.common.Envelope" envelope))))))

#+sbcl
(test configuration-variables-are-checked
  (unwind-protect
       (progn
         (sb-posix:setenv "SW4RM_ROUTER_ADDR" "" 1)
         (sb-posix:setenv "SW4RM_TIMEOUT_MS" "" 1)
         (is (equal "http://localhost:50051" (endpoints-router (make-default-endpoints))))
         (is (= 30000 (agent-config-timeout-ms (load-config-from-env))))
         (sb-posix:setenv "SW4RM_TIMEOUT_MS" "30s" 1)
         (signals validation-error (load-config-from-env)))
    (sb-posix:unsetenv "SW4RM_ROUTER_ADDR")
    (sb-posix:unsetenv "SW4RM_TIMEOUT_MS")))

(test error-handling-restarts-work
  (let ((attempts 0) (seen nil))
    (is (eq :done
            (with-sw4rm-error-handling
                (:default-handler (lambda (e)
                                    (push e seen)
                                    (invoke-sw4rm-restart 'retry-operation)))
              (when (< (incf attempts) 3)
                (error 'validation-error :message "m" :field "f" :constraint "c"))
              :done)))
    (is (= 3 attempts))
    (is (= 2 (length seen)))
    (signals validation-error
      (with-sw4rm-error-handling ()
        (error 'validation-error :message "m" :field "f" :constraint "c")))))

(test an-expired-handoff-cannot-be-accepted
  (let ((client (make-instance 'handoff-client :address "unused" :channel :none)))
    (initiate-handoff client '(:request-id "h" :from-agent "a" :to-agent "b" :reason "r"
                               :timeout-ms 1000 :created-at 1))
    (is (null (get-pending-handoffs client "b")))
    (is (eq :expired (getf (get-handoff-status client "h") :status)))
    (signals rpc-error (accept-handoff client "h"))))

;;; =======================================================================
;;;  Interceptors
;;; =======================================================================

(in-suite sw4rm-suite)

(test logging-interceptor-hides-content
  (let* ((lines nil)
         (request '(:message-id "m-1" :producer-id "a" :payload "LEAKMARK" :note "LEAKMARK"))
         (table (alexandria:plist-hash-table request))
         (logger (lambda (time level message)
                   (declare (ignore time level))
                   (push message lines)))
         (chain (make-interceptor-chain)))
    (add-interceptor chain (make-logging-interceptor :logger logger))
    (dolist (data (list request table (alexandria:plist-alist request)))
      (is (eq data (process-request chain data)))
      (process-response chain data)
      (is (search "m-1" (first lines))))
    (is (notany (lambda (line) (search "LEAKMARK" line)) lines))))
