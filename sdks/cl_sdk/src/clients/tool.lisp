;;;; tool.lisp - Tool Service client for SW4RM
;;;;
;;;; Provides methods for executing tool calls with support for both unary
;;;; and streaming responses.

(in-package :sw4rm-sdk)

;;;; Client Class

(defclass tool-client (base-client)
  ()
  (:documentation "Client for the SW4RM Tool Service.

The tool service provides:
- Unary tool execution (single request/response)
- Streaming tool execution (for long-running operations)
- Tool cancellation (best-effort)
- Tool discovery and listing

Tools are executed by registered providers and may operate within
worktree contexts for file system access."))

;;;; RPC Methods

(defgeneric call-tool (client tool-call)
  (:documentation "Execute a unary tool call.

Invokes a tool and waits for the complete result. Suitable for quick
operations that complete in under a few seconds.

Args:
  client: The tool-client instance.
  tool-call: Tool call plist with:
    :call-id (string) - Unique call identifier
    :tool-name (string) - Tool name to invoke
    :provider-id (string) - Tool provider identifier
    :args (bytes or string) - Tool arguments (JSON-encoded)
    :content-type (string, optional) - MIME type of the arguments
    :policy (plist, optional) - ExecutionPolicy that the provider applies:
      :timeout (:seconds N), :max-retries, :backoff, :worktree-required,
      :network-policy, :privilege-level, :budget-cpu-ms, :budget-wall-ms
    :timeout-ms (integer, optional) - Time limit of this call, instead of the
      timeout of the client

Returns:
  Tool frame plist with :call-id, :frame-no, :final, :content-type, :data
  (bytes) and :summary (bytes).

Signals:
  RPC-ERROR: If tool call fails.

Example:
  (call-tool client
             (list :call-id \"call-123\"
                   :tool-name \"read-file\"
                   :provider-id \"filesystem\"
                   :args \"{\\\"path\\\": \\\"/etc/hosts\\\"}\"))"))

(defmethod call-tool ((client tool-client) tool-call)
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-tool-call tool-call))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.tool.ToolService/Call"
                            request-bytes
                            :deadline-ms (or (getf tool-call :timeout-ms)
                                             (client-timeout-ms client)))))
      (decode-tool-frame response-bytes))))

(defgeneric stream-tool-call (client tool-call handler-fn)
  (:documentation "Execute a streaming tool call.

Invokes a tool that returns results incrementally via streaming. The
handler function is called for each frame received from the tool.

Args:
  client: The tool-client instance.
  tool-call: Tool call plist (same format as CALL-TOOL).
  handler-fn: Function called for each result frame. Takes one argument:
              the tool frame plist, or NIL once when the stream ends normally.
              The last frame has :final T; without one the result is incomplete.

Returns:
  Stream handle, at once. WAIT-FOR-STREAM waits for the end and signals errors.

Signals:
  RPC-ERROR: If tool call fails.

Example:
  (defun handle-frame (frame)
    (format t \"Progress: ~A~%\" (getf frame :data)))

  (stream-tool-call client
                    (list :call-id \"call-124\"
                          :tool-name \"compile-large-project\"
                          :provider-id \"build\"
                          :args \"{\\\"target\\\": \\\"all\\\"}\")
                    #'handle-frame)"))

(defmethod stream-tool-call ((client tool-client) tool-call handler-fn)
  (ensure-connected client)
  (let ((request-bytes (encode-tool-call tool-call)))
    (grpc-server-stream
     (client-channel client)
     "/sw4rm.tool.ToolService/CallStream"
     request-bytes
     (lambda (response-bytes)
       (if response-bytes
           (let ((frame (decode-tool-frame response-bytes)))
             (when frame
               (funcall handler-fn frame)))
           (funcall handler-fn nil)))
     :deadline-ms (or (getf tool-call :timeout-ms) 0))))

(defgeneric cancel-tool-call (client call-id)
  (:documentation "Cancel a running tool call (best effort).

Requests cancellation of a tool call. The tool provider may or may not
support cancellation. If supported, the tool will attempt to abort and
return an error frame.

Args:
  client: The tool-client instance.
  call-id: Unique identifier of the call to cancel.

Returns:
  Cancellation response plist with :cancelled boolean.

Signals:
  RPC-ERROR: If cancellation request fails.

Example:
  (cancel-tool-call client \"call-123\")"))

(defmethod cancel-tool-call ((client tool-client) call-id)
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-tool-call (list :call-id call-id)))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.tool.ToolService/Cancel"
                            request-bytes
                            :deadline-ms (client-timeout-ms client))))
      (decode-tool-error response-bytes))))

(defgeneric list-tools (client &optional provider-id)
  (:documentation "List available tools, optionally filtered by provider.

Retrieves the catalog of available tools and their metadata. Can be
filtered to a specific provider or list all tools across providers.

Args:
  client: The tool-client instance.
  provider-id: Optional provider ID to filter by.

Returns:
  List of tool descriptor plists, each with:
    :tool-name (string) - Tool name
    :provider-id (string) - Provider identifier
    :description (string) - Tool description
    :input-schema (string) - JSON Schema URL for input
    :output-schema (string) - JSON Schema URL for output
    :idempotent (boolean) - Whether tool is idempotent
    :needs-worktree (boolean) - Whether tool requires worktree
    :default-timeout-ms (integer) - Default timeout

Signals:
  RPC-ERROR: If listing fails.

Example:
  ;; List all tools
  (list-tools client)

  ;; List tools from filesystem provider
  (list-tools client \"filesystem\")"))

(defmethod list-tools ((client tool-client) &optional provider-id)
  (ensure-connected client)
  (with-retry ((client-retry-max-attempts client))
    (let* ((request-bytes (encode-list-tools-request provider-id))
           (response-bytes (grpc-unary-call
                            (client-channel client)
                            "/sw4rm.tool.ToolService/ListTools"
                            request-bytes
                            :deadline-ms (client-timeout-ms client))))
      (decode-list-tools-response response-bytes))))
