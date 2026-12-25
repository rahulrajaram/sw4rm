;;;; tool-streaming.lisp -- Tool client and connector client example
;;;;
;;;; Demonstrates the SW4RM tool execution and provider registration subsystem:
;;;;   1. Registering a tool provider with the Connector Service
;;;;   2. Executing a unary tool call
;;;;   3. Executing a streaming tool call with a frame handler
;;;;   4. Asking to cancel a tool call
;;;;
;;;; Prerequisites:
;;;;   - Quicklisp installed (https://www.quicklisp.org/)
;;;;
;;;; Run:
;;;;   sbcl --load examples/tool-streaming.lisp

;;; ---------------------------------------------------------------------------
;;; Step 0: Ensure Quicklisp is available, then load the SDK
;;; ---------------------------------------------------------------------------

;;; Ensure Quicklisp is available
#-quicklisp
(let ((quicklisp-init (merge-pathnames "quicklisp/setup.lisp" (user-homedir-pathname))))
  (when (probe-file quicklisp-init)
    (load quicklisp-init)))

;; Load the SDK that this file belongs to
(push (uiop:pathname-parent-directory-pathname
       (uiop:pathname-directory-pathname *load-truename*))
      asdf:*central-registry*)

(ql:quickload :sw4rm-sdk)

(defpackage #:tool-streaming-example
  (:use #:cl #:sw4rm-sdk))

(in-package #:tool-streaming-example)

;;; ---------------------------------------------------------------------------
;;; Part A: Connector Client -- Provider Registration
;;; ---------------------------------------------------------------------------

(format t "~&;; === Part A: Connector Client -- Provider Registration ===~%")

(defvar *config*
  (make-agent-config
   :agent-id "tool-agent-1"
   :name "ToolDemoAgent"
   :description "Demonstrates tool client and connector client usage."
   :version "0.7.0"
   :capabilities '("tool-execution" "streaming")
   :endpoints (make-default-endpoints)
   :timeout-ms 30000
   :retry-max-attempts 3
   :heartbeat-interval-ms 30000))

;; Create a connector client for tool provider registration.
(defvar *connector*
  (make-instance 'connector-client
                 :address (endpoints-connector (agent-config-endpoints *config*))))

(format t ";;   Connector service: ~A~%" (endpoints-connector (agent-config-endpoints *config*)))

;; Define a tool catalog for our provider.
;; Each tool descriptor specifies its schema and execution properties.
(defvar *tool-catalog*
  (list
   (list :tool-name "shell_exec"
         :input-schema "{\"type\": \"object\", \"properties\": {\"command\": {\"type\": \"string\"}}}"
         :output-schema "{\"type\": \"object\", \"properties\": {\"stdout\": {\"type\": \"string\"}}}"
         :idempotent nil
         :needs-worktree t
         :default-timeout-s 60
         :max-concurrency 4
         :side-effects "runs a process")
   (list :tool-name "file_read"
         :input-schema "{\"type\": \"object\", \"properties\": {\"path\": {\"type\": \"string\"}}}"
         :output-schema "{\"type\": \"object\", \"properties\": {\"content\": {\"type\": \"string\"}}}"
         :idempotent t
         :needs-worktree t
         :default-timeout-s 10
         :max-concurrency 8
         :side-effects "none")))

(format t ";;   Tool catalog: ~{~A~^, ~}~%"
        (mapcar (lambda (t-desc) (getf t-desc :tool-name)) *tool-catalog*))

;; Register the provider. Without a connector service, the call fails.
(handler-case
    (format t ";;   Registered: ~S~%"
            (register-provider *connector* "shell-provider-1" *tool-catalog*))
  (rpc-error (e)
    (format t ";;   No answer from a connector service: ~A~%" e)))

;;; ---------------------------------------------------------------------------
;;; Part B: Tool Client -- Unary Tool Call
;;; ---------------------------------------------------------------------------

(format t "~&~%;; === Part B: Tool Client -- Unary Tool Call ===~%")

;; Create a tool client.
(defvar *tool-client*
  (make-instance 'tool-client
                 :address (endpoints-tool (agent-config-endpoints *config*))))

;; Build a tool call request.
(defvar *call-id* (generate-uuid))

(defvar *tool-call*
  (list :call-id *call-id*
        :tool-name "file_read"
        :provider-id "shell-provider-1"
        :args "{\"path\": \"/tmp/example.txt\", \"encoding\": \"utf-8\"}"
        :content-type "application/json"
        :timeout-ms 10000))

(format t ";;   Tool call:~%")
(format t ";;     call-id    : ~A~%" (getf *tool-call* :call-id))
(format t ";;     tool-name  : ~A~%" (getf *tool-call* :tool-name))
(format t ";;     provider-id: ~A~%" (getf *tool-call* :provider-id))

;; The answer is one frame: :call-id, :frame-no, :final, :content-type, :data, :summary.
(handler-case
    (format t ";;   Result: ~S~%" (call-tool *tool-client* *tool-call*))
  (rpc-error (e)
    (format t ";;   No answer from a tool service: ~A~%" e)))

;;; ---------------------------------------------------------------------------
;;; Part C: Tool Client -- Streaming Tool Call
;;; ---------------------------------------------------------------------------

(format t "~&~%;; === Part C: Tool Client -- Streaming Tool Call ===~%")

(defvar *stream-call-id* (generate-uuid))

(defvar *stream-tool-call*
  (list :call-id *stream-call-id*
        :tool-name "shell_exec"
        :provider-id "shell-provider-1"
        :args "{\"command\": \"find . -name '*.lisp' -type f\"}"
        :content-type "application/json"
        :timeout-ms 60000))

(format t ";;   Streaming call-id: ~A~%" *stream-call-id*)

;; Define a frame handler that processes streaming results.
(defvar *frame-count* 0)

(defun handle-stream-frame (frame)
  "Handler called for each frame of a streaming tool call, then once with NIL."
  (when frame
    (incf *frame-count*)
    (format t ";;   [frame ~D] ~A~%" *frame-count* frame)))

;; STREAM-TOOL-CALL returns at once. WAIT-FOR-STREAM reports how the stream ended.
(handler-case
    (wait-for-stream
     (stream-tool-call *tool-client* *stream-tool-call* #'handle-stream-frame))
  (rpc-error (e)
    (format t ";;   No answer from a tool service: ~A~%" e)))

;;; ---------------------------------------------------------------------------
;;; Part D: Tool Client -- Cancel Tool Call
;;; ---------------------------------------------------------------------------

(format t "~&~%;; === Part D: Tool Client -- Cancel Tool Call ===~%")

(format t ";;   Cancelling call-id: ~A~%" *stream-call-id*)

;; Cancellation is best effort. This call has already ended, so there is nothing left
;; to stop. To cancel a running call, do this before WAIT-FOR-STREAM returns.
(handler-case
    (format t ";;   Answer: ~S~%" (cancel-tool-call *tool-client* *stream-call-id*))
  (rpc-error (e)
    (format t ";;   No answer from a tool service: ~A~%" e)))

;;; ---------------------------------------------------------------------------
;;; Summary
;;; ---------------------------------------------------------------------------

(format t "~&~%;; Tool streaming example complete.~%")
(format t ";; Key takeaways:~%")
(format t ";;   - connector-client / register-provider for tool provider registration~%")
(format t ";;   - Tool descriptors with input/output schemas and execution properties~%")
(format t ";;   - tool-client / call-tool for unary (request-response) tool execution~%")
(format t ";;   - stream-tool-call with handler-fn for streaming results~%")
(format t ";;   - cancel-tool-call for best-effort cancellation~%")
