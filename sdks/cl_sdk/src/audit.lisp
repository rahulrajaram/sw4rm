;;;; audit.lisp
;;;; Audit proof and verification support for SW4RM protocol

(in-package :sw4rm-sdk)

;;; Audit Data Structures

(defstruct audit-proof
  "Proof that an actor performed an action on an envelope.

PROOF-DATA is lower-case hex and covers every other slot except VERIFIED, which
the application may set and the SDK does not read."
  (proof-id nil :type (or null string))
  (proof-type nil :type (or null keyword))
  (proof-data nil :type t)
  (created-at (get-universal-time) :type (or integer string))
  (verified nil :type boolean)
  (actor-id "" :type string)
  (action "" :type (or string keyword)))

(defstruct audit-policy
  "Policy governing audit requirements."
  (policy-id nil :type (or null string))
  (require-proof nil :type boolean)
  (verification-level nil :type (or null keyword))
  (retention-days nil :type (or null integer)))

(defstruct audit-record
  "Record of an auditable action."
  (record-id nil :type (or null string))
  (envelope-id nil :type (or null string))
  (action nil :type (or null keyword))
  (actor-id nil :type (or null string))
  (timestamp (get-universal-time) :type integer)
  (proof nil :type (or null audit-proof))
  (metadata nil :type list))

;;; Auditor Protocol

(defgeneric create-proof (auditor envelope policy &key action)
  (:documentation "Create an audit proof for an envelope.

   Args:
     auditor: Auditor instance
     envelope: Envelope to create proof for
     policy: Audit policy to apply
     action: What was done to the envelope, such as :send

   Returns:
     audit-proof struct"))

(defgeneric verify-proof (auditor proof envelope)
  (:documentation "Verify an audit proof against an envelope.

   Args:
     auditor: Auditor instance
     proof: audit-proof struct
     envelope: Envelope to verify against

   Returns:
     T if proof is valid, NIL otherwise"))

(defgeneric record-audit (auditor record)
  (:documentation "Record an audit event.

   Args:
     auditor: Auditor instance
     record: audit-record struct

   Returns:
     The record-id"))

(defgeneric query-records (auditor &key envelope-id action actor-id from-time to-time limit)
  (:documentation "Query audit records.

   Args:
     auditor: Auditor instance
     envelope-id: Filter by envelope ID
     action: Filter by action keyword
     actor-id: Filter by actor ID
     from-time: Filter by minimum timestamp
     to-time: Filter by maximum timestamp
     limit: Maximum number of records to return

   Returns:
     List of audit-record structs"))

;;; No-Op Auditor (for testing/development)

(defclass no-op-auditor ()
  ()
  (:documentation "Auditor that does nothing. Useful for testing."))

(defmethod create-proof ((auditor no-op-auditor) envelope policy &key action)
  "Create a no-op proof."
  (declare (ignore envelope policy action))
  (make-audit-proof
   :proof-id (format nil "noop-~A" (get-universal-time))
   :proof-type :no-op
   :proof-data nil
   :created-at (get-universal-time)
   :verified t))

(defmethod verify-proof ((auditor no-op-auditor) proof envelope)
  "Always returns T for no-op proofs."
  (declare (ignore proof envelope))
  t)

(defmethod record-audit ((auditor no-op-auditor) record)
  "Does not record anything."
  (declare (ignore record))
  nil)

(defmethod query-records ((auditor no-op-auditor) &key envelope-id action actor-id from-time to-time limit)
  "Always returns empty list."
  (declare (ignore envelope-id action actor-id from-time to-time limit))
  nil)

;;; In-Memory Auditor

(defclass in-memory-auditor ()
  ((records
    :initarg :records
    :accessor audit-records
    :type list
    :initform nil
    :documentation "List of audit records, newest first.")

   (max-records
    :initarg :max-records
    :accessor max-records
    :type (integer 0 *)
    :initform 10000
    :documentation "Maximum number of records to retain.")

   (actor-id
    :initarg :actor-id
    :reader auditor-actor-id
    :initform nil
    :documentation "The agent using this auditor. The default is the producer of
each envelope, which is wrong for an agent that received it.")

   (key
    :initarg :key
    :reader auditor-key
    :initform nil
    :documentation "Octets. With a key the auditor makes and accepts keyed proofs
only; without one anyone can make a valid proof.")

   (lock
    :accessor auditor-lock
    :initform (bt:make-lock "auditor-lock")
    :documentation "Lock for thread-safe operations."))
  (:documentation "In-memory auditor for development and testing.
                   Records are kept in memory and pruned when max-records is exceeded."))

(defmethod create-proof ((auditor in-memory-auditor) envelope policy &key (action ""))
  "Create a keyed proof if the auditor has a key, else a simple one."
  (declare (ignore policy))
  (let ((actor-id (auditor-actor-id auditor)))
    (if (auditor-key auditor)
        (create-keyed-proof envelope (auditor-key auditor) :actor-id actor-id :action action)
        (create-simple-proof envelope :actor-id actor-id :action action))))

(defmethod verify-proof ((auditor in-memory-auditor) proof envelope)
  "Check a proof of the kind this auditor creates."
  (if (auditor-key auditor)
      (verify-keyed-proof proof envelope (auditor-key auditor))
      (verify-audit-proof proof envelope)))

(defmethod record-audit ((auditor in-memory-auditor) record)
  "Record an audit event in memory."
  (bt:with-lock-held ((auditor-lock auditor))
    (push record (audit-records auditor))

    ;; Prune if needed
    (when (> (length (audit-records auditor)) (max-records auditor))
      (setf (audit-records auditor)
            (subseq (audit-records auditor) 0 (max-records auditor))))

    (audit-record-record-id record)))

(defmethod query-records ((auditor in-memory-auditor)
                         &key envelope-id action actor-id from-time to-time limit)
  "Query audit records from memory."
  (let ((results (audit-records auditor)))

    ;; Apply filters
    (when envelope-id
      (setf results (remove-if-not
                     (lambda (r) (equal (audit-record-envelope-id r) envelope-id))
                     results)))

    (when action
      (setf results (remove-if-not
                     (lambda (r) (eq (audit-record-action r) action))
                     results)))

    (when actor-id
      (setf results (remove-if-not
                     (lambda (r) (equal (audit-record-actor-id r) actor-id))
                     results)))

    (when from-time
      (setf results (remove-if-not
                     (lambda (r) (>= (audit-record-timestamp r) from-time))
                     results)))

    (when to-time
      (setf results (remove-if-not
                     (lambda (r) (<= (audit-record-timestamp r) to-time))
                     results)))

    ;; Apply limit
    (if limit
        (subseq results 0 (min limit (length results)))
        results)))

(defgeneric clear-records (backend &key namespace)
  (:documentation "Clear stored records, optionally filtered by namespace."))

(defmethod clear-records ((auditor in-memory-auditor) &key &allow-other-keys)
  "Clear all audit records.

   Args:
     auditor: In-memory auditor instance"
  (bt:with-lock-held ((auditor-lock auditor))
    (setf (audit-records auditor) nil)))

;;; Utility Functions

(defparameter *audit-covered-fields*
  '((:message-id . :text) (:idempotency-token . :text) (:producer-id . :text)
    (:correlation-id . :text) (:parent-correlation-id . :text)
    (:sequence-number . :integer) (:retry-count . :integer)
    (:message-type . :integer) (:content-type . :text)
    (:content-length . :integer) (:repo-id . :text) (:worktree-id . :text)
    (:hlc-timestamp . :text) (:ttl-ms . :integer))
  "Envelope fields that travel on the wire, in proof order, except :timestamp and
:payload, which follow. :state is left out because it changes while the message
is being handled.")

(defparameter *audit-other-fields*
  '(:timestamp :payload :state :audit-proof :audit-policy-id :effective-policy-id
    :delivery-seq)
  "Other known keys. The first two are covered separately; the rest are not
covered. The router client adds :delivery-seq to each envelope it receives.")

(defun %audit-octets (value)
  "VALUE as octets: a string as UTF-8, an integer in decimal, a symbol by its
lower-case name, NIL as nothing."
  (etypecase value
    (null (make-array 0 :element-type '(unsigned-byte 8)))
    (string (babel:string-to-octets value :encoding :utf-8))
    (integer (%audit-octets (format nil "~D" value)))
    (symbol (%audit-octets (string-downcase (symbol-name value))))
    (vector (coerce value '(simple-array (unsigned-byte 8) (*))))))

(defun %audit-frame (parts)
  "Join PARTS with their lengths, so that no two part lists look the same."
  (apply #'concatenate '(simple-array (unsigned-byte 8) (*))
         (loop for part in parts
               for octets = (%audit-octets part)
               collect (loop for shift from 56 downto 0 by 8
                             collect (ldb (byte 8 shift) (length octets)))
               collect octets)))

(defun %envelope-digest (envelope)
  (loop for field in envelope by #'cddr
        unless (or (assoc field *audit-covered-fields*)
                   (member field *audit-other-fields*))
          do (error 'validation-error
                    :message (format nil "An audit proof cannot cover ~S" field)
                    :field (string-downcase (princ-to-string field))
                    :constraint "must be an envelope field"))
  (let ((timestamp (getf envelope :timestamp)))
    (ironclad:digest-sequence
     :sha256
     (%audit-frame
      (append (list "sw4rm-envelope-v1")
              (loop for (field . kind) in *audit-covered-fields*
                    for value = (getf envelope field)
                    collect (if (eq kind :integer) (or value 0) value))
              ;; As in the codecs, the key means the timestamp was sent, and a
              ;; missing part of it is zero.
              (if (get-properties envelope '(:timestamp))
                  (list (getf timestamp :seconds 0) (getf timestamp :nanos 0))
                  (list nil nil))
              (list (getf envelope :payload)))))))

(defun compute-envelope-hash (envelope)
  "Hash the wire fields of an envelope, except its delivery :STATE.

   Args:
     envelope: Envelope property list, as made by MAKE-ENVELOPE

   Returns:
     Hex string of the SHA-256 hash

   Signals VALIDATION-ERROR for a key that is not part of an envelope, because
   leaving it out silently would give false assurance."
  (ironclad:byte-array-to-hex-string (%envelope-digest envelope)))

(defun %proof-data (proof envelope key)
  "Hex hash of PROOF's details and ENVELOPE, or their HMAC if KEY is non-NIL."
  (let ((message (%audit-frame (list "sw4rm-audit-proof-v1"
                                     (%envelope-digest envelope)
                                     (audit-proof-proof-id proof)
                                     (audit-proof-actor-id proof)
                                     (audit-proof-action proof)
                                     (audit-proof-created-at proof)))))
    (ironclad:byte-array-to-hex-string
     (if key
         (let ((mac (ironclad:make-mac :hmac key :sha256)))
           (ironclad:update-mac mac message)
           (ironclad:produce-mac mac))
         (ironclad:digest-sequence :sha256 message)))))

(defun %audit-key (key)
  "KEY as octets. Signals VALIDATION-ERROR if it is empty."
  (when (zerop (length key))
    (error 'validation-error
           :message "An audit proof key must not be empty"
           :field "key"
           :constraint "must be non-empty octets"))
  (coerce key '(simple-array (unsigned-byte 8) (*))))

(defun %create-proof (envelope proof-type key actor-id action)
  (let ((proof (make-audit-proof
                :proof-id (format nil "proof-~A-~A" (get-universal-time) (random 1000000))
                :proof-type proof-type
                :actor-id (or actor-id (getf envelope :producer-id) "unknown")
                :action action)))
    (setf (audit-proof-proof-data proof) (%proof-data proof envelope key))
    proof))

(defun create-simple-proof (envelope &key actor-id (action ""))
  "Record that ACTOR-ID performed ACTION on this exact envelope.

   The proof is a plain hash. It shows that the envelope, actor, action or time
   was changed by accident or mixed up, but anyone who can change them can also
   make a new proof. Use CREATE-KEYED-PROOF to prevent that. Any SDK can check
   the result.

   Args:
     envelope: Envelope property list
     actor-id: Who acted (default: the envelope's producer)
     action: String or keyword; a keyword is recorded by its lower-case name

   Returns:
     audit-proof struct"
  (%create-proof envelope :sha256-hash nil actor-id action))

(defun create-keyed-proof (envelope key &key actor-id (action ""))
  "Like CREATE-SIMPLE-PROOF, but only holders of KEY (octets) can make one.

   Every holder can, so a shared key does not show which of them did. Use a
   random key of at least 32 octets."
  (%create-proof envelope :hmac-sha256 (%audit-key key) actor-id action))

(defun verify-audit-proof (proof envelope)
  "Return T if a simple proof matches ENVELOPE and its own details.

   A no-op proof proves nothing and is rejected. So is a keyed proof, which
   needs VERIFY-KEYED-PROOF."
  (and (eq (audit-proof-proof-type proof) :sha256-hash)
       (equal (audit-proof-proof-data proof) (%proof-data proof envelope nil))))

(defun verify-keyed-proof (proof envelope key)
  "Return T if a holder of KEY made this proof for ENVELOPE.

   A simple proof is rejected, so nobody can swap one in for a keyed proof."
  (let ((key (%audit-key key)))
    (and (eq (audit-proof-proof-type proof) :hmac-sha256)
         (stringp (audit-proof-proof-data proof))
         ;; Compares every octet, so that timing says nothing about a guess.
         (ironclad:constant-time-equal
          (%audit-octets (audit-proof-proof-data proof))
          (%audit-octets (%proof-data proof envelope key))))))

(defun create-audit-record (&key record-id envelope-id action actor-id proof metadata)
  "Create an audit record.

   Args:
     record-id: Unique record identifier
     envelope-id: Associated envelope ID
     action: Action keyword (:send, :receive, :process, etc.)
     actor-id: ID of the actor performing the action
     proof: Optional audit-proof struct
     metadata: Optional metadata plist

   Returns:
     audit-record struct"
  (make-audit-record
   :record-id (or record-id
                 (format nil "record-~A-~A"
                        (get-universal-time)
                        (random 1000000)))
   :envelope-id envelope-id
   :action action
   :actor-id actor-id
   :timestamp (get-universal-time)
   :proof proof
   :metadata metadata))

(defun audit-record-to-plist (record)
  "Convert an audit record to a property list.

   Args:
     record: audit-record struct

   Returns:
     Property list"
  (list :record-id (audit-record-record-id record)
        :envelope-id (audit-record-envelope-id record)
        :action (audit-record-action record)
        :actor-id (audit-record-actor-id record)
        :timestamp (audit-record-timestamp record)
        :proof (when (audit-record-proof record)
                 (list :proof-id (audit-proof-proof-id (audit-record-proof record))
                       :proof-type (audit-proof-proof-type (audit-record-proof record))
                       :verified (audit-proof-verified (audit-record-proof record))))
        :metadata (audit-record-metadata record)))

(defun make-default-audit-policy (&key (require-proof t)
                                      (verification-level :basic)
                                      (retention-days 90))
  "Create a default audit policy.

   Args:
     require-proof: Whether proofs are required (default T)
     verification-level: Level of verification (:none, :basic, :strict)
     retention-days: Number of days to retain records (default 90)

   Returns:
     audit-policy struct"
  (make-audit-policy
   :policy-id (format nil "policy-~A" (get-universal-time))
   :require-proof require-proof
   :verification-level verification-level
   :retention-days retention-days))
