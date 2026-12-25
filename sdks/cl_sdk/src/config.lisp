;;;; config.lisp - Configuration structures and loaders

(in-package #:sw4rm-sdk)

;;;; Service Endpoints
;;;
;;; Configuration for all SW4RM service addresses.

(defstruct endpoints
  "Service endpoint addresses for SW4RM infrastructure.

All endpoints are strings in 'http://host:port' format (e.g., 'http://localhost:50051').
Implementations SHOULD honor environment variable overrides for deployment flexibility."
  (router
   (format nil "http://~A:~D" *default-host* +default-router-port+)
   :type string)
  (registry
   (format nil "http://~A:~D" *default-host* +default-registry-port+)
   :type string)
  (scheduler
   (format nil "http://~A:~D" *default-host* +default-scheduler-port+)
   :type string)
  (hitl
   (format nil "http://~A:~D" *default-host* +default-hitl-port+)
   :type string)
  (worktree
   (format nil "http://~A:~D" *default-host* +default-worktree-port+)
   :type string)
  (tool
   (format nil "http://~A:~D" *default-host* +default-tool-port+)
   :type string)
  (connector
   (format nil "http://~A:~D" *default-host* +default-connector-port+)
   :type string)
  (negotiation
   (format nil "http://~A:~D" *default-host* +default-negotiation-port+)
   :type string)
  (reasoning
   (format nil "http://~A:~D" *default-host* +default-reasoning-port+)
   :type string)
  (logging
   (format nil "http://~A:~D" *default-host* +default-logging-port+)
   :type string))

;;;; Agent Configuration
;;;
;;; Comprehensive configuration for agent runtime behavior.

(defstruct agent-config
  "Agent runtime configuration.

Specifies agent identity, capabilities, service endpoints, and operational parameters
such as timeouts and retry policies."
  (agent-id
   "agent-1"
   :type string
   :read-only t)
  (name
   "Agent"
   :type string)
  (description
   nil
   :type (or null string))
  (version
   "0.1.0"
   :type string)
  (capabilities
   nil
   :type list)                    ; List of capability strings this agent provides
  (endpoints
   (make-default-endpoints)
   :type endpoints)
  (timeout-ms
   *default-timeout-ms*
   :type integer)                 ; Default timeout for operations in milliseconds
  (retry-max-attempts
   *default-retry-max-attempts*
   :type integer)                 ; Maximum number of retry attempts for failed operations
  (heartbeat-interval-ms
   *default-heartbeat-interval-ms*
   :type integer)                 ; Interval between heartbeat messages in milliseconds
  (communication-class
   2
   :type integer)                 ; 0=unspecified, 1=privileged, 2=standard, 3=bulk
  (modalities-supported
   '("application/json")
   :type list)                    ; Supported modalities/content-types
  (public-key
   nil
   :type (or null (simple-array (unsigned-byte 8) (*))))
  (metadata
   nil
   :type list))                   ; Optional key/value metadata alist

;;;; Configuration Constructors
;;;
;;; Functions for creating configuration with environment variable overrides.

(defun %env (name)
  "Return the environment variable NAME, or NIL if it is not set or empty."
  (let ((value (uiop:getenv name)))
    (when (and value (plusp (length (string-trim " " value))))
      value)))

(defun %env-integer (name default)
  (let ((value (%env name)))
    (if value
        (or (ignore-errors (parse-integer value))
            (error 'validation-error :message (format nil "~A is ~S" name value)
                                     :field name :constraint "must be an integer"))
        default)))

(defun make-default-endpoints ()
  "Create endpoints configuration with environment variable overrides.

Environment variables (SW4RM_* prefix):
  SW4RM_ROUTER_ADDR     - Router service address
  SW4RM_REGISTRY_ADDR   - Registry service address
  SW4RM_SCHEDULER_ADDR  - Scheduler service address
  SW4RM_HITL_ADDR       - HITL service address
  SW4RM_WORKTREE_ADDR   - Worktree service address
  SW4RM_TOOL_ADDR       - Tool service address
  SW4RM_CONNECTOR_ADDR  - Connector service address
  SW4RM_NEGOTIATION_ADDR - Negotiation service address
  SW4RM_REASONING_ADDR  - Reasoning service address
  SW4RM_LOGGING_ADDR    - Logging service address

Returns:
  ENDPOINTS structure with defaults overridden by environment variables."
  (make-endpoints
   :router (or (%env "SW4RM_ROUTER_ADDR")
               (format nil "http://~A:~D" *default-host* +default-router-port+))
   :registry (or (%env "SW4RM_REGISTRY_ADDR")
                 (format nil "http://~A:~D" *default-host* +default-registry-port+))
   :scheduler (or (%env "SW4RM_SCHEDULER_ADDR")
                  (format nil "http://~A:~D" *default-host* +default-scheduler-port+))
   :hitl (or (%env "SW4RM_HITL_ADDR")
             (format nil "http://~A:~D" *default-host* +default-hitl-port+))
   :worktree (or (%env "SW4RM_WORKTREE_ADDR")
                 (format nil "http://~A:~D" *default-host* +default-worktree-port+))
   :tool (or (%env "SW4RM_TOOL_ADDR")
             (format nil "http://~A:~D" *default-host* +default-tool-port+))
   :connector (or (%env "SW4RM_CONNECTOR_ADDR")
                  (format nil "http://~A:~D" *default-host* +default-connector-port+))
   :negotiation (or (%env "SW4RM_NEGOTIATION_ADDR")
                    (format nil "http://~A:~D" *default-host* +default-negotiation-port+))
   :reasoning (or (%env "SW4RM_REASONING_ADDR")
                  (format nil "http://~A:~D" *default-host* +default-reasoning-port+))
   :logging (or (%env "SW4RM_LOGGING_ADDR")
                (format nil "http://~A:~D" *default-host* +default-logging-port+))))

(defun load-config-from-env ()
  "Load agent configuration from environment variables.

Environment variables:
  AGENT_ID               - Agent identifier (default: 'agent-1')
  AGENT_NAME             - Agent display name (default: 'Agent')
  AGENT_DESCRIPTION      - Agent description
  AGENT_VERSION          - Agent version (default: '0.1.0')
  AGENT_CAPABILITIES     - Comma-separated capability list
  AGENT_COMMUNICATION_CLASS - Integer communication class (0..3)
  AGENT_MODALITIES_SUPPORTED - Comma-separated modalities list
  SW4RM_TIMEOUT_MS       - Default timeout in milliseconds
  SW4RM_RETRY_MAX_ATTEMPTS - Maximum retry attempts
  SW4RM_HEARTBEAT_INTERVAL_MS - Heartbeat interval in milliseconds

Plus all SW4RM_*_ADDR variables for service endpoints (see MAKE-DEFAULT-ENDPOINTS).

Returns:
  AGENT-CONFIG structure with values from environment or defaults."
  (make-agent-config
   :agent-id (or (%env "AGENT_ID") "agent-1")
   :name (or (%env "AGENT_NAME") "Agent")
   :description (%env "AGENT_DESCRIPTION")
   :version (or (%env "AGENT_VERSION") "0.1.0")
   :capabilities (if-let ((raw (%env "AGENT_CAPABILITIES")))
                  (loop for part in (uiop:split-string raw :separator ",")
                        for trimmed = (string-trim '(#\Space #\Tab) part)
                        unless (string= trimmed "")
                        collect trimmed)
                  nil)
   :endpoints (make-default-endpoints)
   :timeout-ms (%env-integer "SW4RM_TIMEOUT_MS" *default-timeout-ms*)
   :retry-max-attempts (%env-integer "SW4RM_RETRY_MAX_ATTEMPTS" *default-retry-max-attempts*)
   :heartbeat-interval-ms (%env-integer "SW4RM_HEARTBEAT_INTERVAL_MS" *default-heartbeat-interval-ms*)
   :communication-class (%env-integer "AGENT_COMMUNICATION_CLASS" 2)
   :modalities-supported (if-let ((raw (%env "AGENT_MODALITIES_SUPPORTED")))
                          (loop for part in (uiop:split-string raw :separator ",")
                                for trimmed = (string-trim '(#\Space #\Tab) part)
                                unless (string= trimmed "")
                                collect trimmed)
                          '("application/json"))))
