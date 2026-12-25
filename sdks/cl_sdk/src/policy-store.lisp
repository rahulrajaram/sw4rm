;;;; policy-store.lisp
;;;; Policy storage and retrieval for SW4RM SDK

(in-package :sw4rm-sdk)

;;; Condition Types

(define-condition policy-not-found (error)
  ((policy-id :initarg :policy-id :reader policy-id))
  (:report (lambda (condition stream)
             (format stream "Policy not found: ~A" (policy-id condition))))
  (:documentation "Signaled when a requested policy is not found."))

(define-condition policy-store-error (error)
  ((store :initarg :store :reader store)
   (operation :initarg :operation :reader operation)
   (reason :initarg :reason :reader reason))
  (:report (lambda (condition stream)
             (format stream "Policy store error in ~A during ~A: ~A"
                     (store condition)
                     (operation condition)
                     (reason condition))))
  (:documentation "Signaled when a policy store operation fails."))

;;; Policy Data Structure

(defstruct policy
  "A policy defining rules or constraints."
  (policy-id nil :type (or null string))
  (name nil :type (or null string))
  (description nil :type (or null string))
  (rules nil :type list)
  (enabled t :type boolean)
  (created-at (get-universal-time) :type integer)
  (updated-at (get-universal-time) :type integer)
  (metadata nil :type list))

;;; Policy Store Protocol

(defgeneric get-policy (store policy-id)
  (:documentation "Retrieve a policy by ID.

   Args:
     store: Policy store instance
     policy-id: Policy identifier (string)

   Returns:
     policy struct or NIL if not found"))

(defgeneric set-policy (store policy)
  (:documentation "Store or update a policy.

   Args:
     store: Policy store instance
     policy: policy struct to store

   Returns:
     The policy-id"))

(defgeneric delete-policy (store policy-id)
  (:documentation "Delete a policy.

   Args:
     store: Policy store instance
     policy-id: Policy identifier (string)

   Returns:
     T if deleted, NIL if not found"))

(defgeneric list-policies (store &key enabled-only)
  (:documentation "List all policies in the store.

   Args:
     store: Policy store instance
     enabled-only: If T, only return enabled policies

   Returns:
     List of policy structs"))

;;; In-Memory Policy Store

(defclass in-memory-policy-store ()
  ((policies
    :accessor store-policies
    :type hash-table
    :initform (make-hash-table :test 'equal)
    :documentation "Hash table mapping policy-id to policy struct.")

   (lock
    :accessor store-lock
    :initform (bt:make-lock "policy-store-lock")
    :documentation "Lock for thread-safe operations."))
  (:documentation "In-memory policy store.
                   Policies are stored in a hash table and lost on restart."))

(defmethod get-policy ((store in-memory-policy-store) policy-id)
  "Get a policy from the in-memory store.

   Args:
     store: in-memory-policy-store instance
     policy-id: Policy identifier

   Returns:
     policy struct or NIL if not found"
  (gethash policy-id (store-policies store)))

(defmethod set-policy ((store in-memory-policy-store) policy)
  "Set a policy in the in-memory store.

   Args:
     store: in-memory-policy-store instance
     policy: policy struct

   Returns:
     The policy-id"
  (bt:with-lock-held ((store-lock store))
    (unless (policy-policy-id policy)
      (setf (policy-policy-id policy)
            (format nil "policy-~A-~A" (get-universal-time) (random 1000000))))

    (setf (policy-updated-at policy) (get-universal-time))
    (setf (gethash (policy-policy-id policy) (store-policies store)) policy)
    (policy-policy-id policy)))

(defmethod delete-policy ((store in-memory-policy-store) policy-id)
  "Delete a policy from the in-memory store.

   Args:
     store: in-memory-policy-store instance
     policy-id: Policy identifier

   Returns:
     T if deleted, NIL if not found"
  (bt:with-lock-held ((store-lock store))
    (remhash policy-id (store-policies store))))

(defmethod list-policies ((store in-memory-policy-store) &key (enabled-only nil))
  "List all policies in the in-memory store.

   Args:
     store: in-memory-policy-store instance
     enabled-only: If T, only return enabled policies

   Returns:
     List of policy structs"
  (let ((results nil))
    (maphash (lambda (id policy)
               (declare (ignore id))
               (when (or (not enabled-only) (policy-enabled policy))
                 (push policy results)))
             (store-policies store))
    results))

(defmethod clear-all-policies ((store in-memory-policy-store))
  "Clear all policies from the store.

   Args:
     store: in-memory-policy-store instance

   Returns:
     Number of policies removed"
  (bt:with-lock-held ((store-lock store))
    (let ((count (hash-table-count (store-policies store))))
      (clrhash (store-policies store))
      count)))

;;; JSON File Policy Store

(defclass json-file-policy-store ()
  ((file-path
    :initarg :file-path
    :accessor store-file-path
    :type pathname
    :initform (merge-pathnames ".sw4rm/policies.json" (user-homedir-pathname))
    :documentation "Path to JSON file storing policies.")

   (cache
    :accessor store-cache
    :type hash-table
    :initform (make-hash-table :test 'equal)
    :documentation "In-memory cache of policies.")

   (lock
    :accessor store-lock
    :initform (bt:make-lock "json-policy-store-lock")
    :documentation "Lock for thread-safe operations."))
  (:documentation "JSON file-based policy store.
                   Policies are cached in memory and persisted to disk."))

(defmethod initialize-instance :after ((store json-file-policy-store) &key)
  "Load policies from file on initialization."
  (load-policies-from-file store))

(defun policy-to-alist (policy)
  "Convert a policy struct to an alist for JSON encoding.

   Args:
     policy: policy struct

   Returns:
     Association list"
  (list (cons :policy-id (policy-policy-id policy))
        (cons :name (policy-name policy))
        (cons :description (policy-description policy))
        (cons :rules (policy-rules policy))
        (cons :enabled (policy-enabled policy))
        (cons :created-at (policy-created-at policy))
        (cons :updated-at (policy-updated-at policy))
        (cons :metadata (policy-metadata policy))))

(defun alist-to-policy (alist)
  "Convert an alist to a policy struct.

   Args:
     alist: Association list from JSON

   Returns:
     policy struct"
  (make-policy
   :policy-id (cdr (assoc :policy-id alist))
   :name (cdr (assoc :name alist))
   :description (cdr (assoc :description alist))
   :rules (cdr (assoc :rules alist))
   :enabled (cdr (assoc :enabled alist))
   :created-at (cdr (assoc :created-at alist))
   :updated-at (cdr (assoc :updated-at alist))
   :metadata (cdr (assoc :metadata alist))))

(defparameter *policy-fields*
  '(:policy-id :name :description :rules :enabled :created-at :updated-at :metadata))

(defun read-policies (file-path)
  "Return the policies stored in FILE-PATH. Anything else in it is an error."
  (loop for entry in (%read-state-file file-path)
        do (unless (and (consp entry) (every #'consp entry)
                        (stringp (cdr (assoc :policy-id entry))))
             (error "A policy has no ID"))
           ;; Dropping an unknown field would lose it on the next save.
           (dolist (field entry)
             (unless (member (car field) *policy-fields*)
               (error "Unknown policy field ~A. The file was written by a newer version"
                      (car field))))
        collect (alist-to-policy entry)))

(defun %policy-table (file-path)
  "Return the policies in FILE-PATH as a hash table, or NIL if there is no file."
  (when (probe-file file-path)
    (let ((table (make-hash-table :test 'equal)))
      (dolist (policy (read-policies file-path) table)
        (setf (gethash (policy-policy-id policy) table) policy)))))

(defun load-policies-from-file (store)
  "Load policies from JSON file into cache.

   A missing file holds no policies. A damaged one is an error, because treating
   it as empty would erase it on the next save.

   Args:
     store: json-file-policy-store instance

   Signals:
     POLICY-STORE-ERROR: If the file cannot be read"
  (bt:with-lock-held ((store-lock store))
    (handler-case
        (let ((table (%policy-table (store-file-path store))))
          (when table
            (setf (store-cache store) table)))
      (error (e)
        (error 'policy-store-error
               :store store
               :operation :load
               :reason (format nil "~A: ~A" (store-file-path store) e))))))

(defun %update-policies (store function)
  "Apply FUNCTION to the policies now in the file. Save them if it returns true.

The file is read again under a lock, so that changes by other processes are kept.
The cache changes only after the save. A new file has mode 0600."
  (bt:with-lock-held ((store-lock store))
    (handler-case
        (let ((path (store-file-path store)))
          (%call-with-state-file-lock
           path
           (lambda ()
             (let* ((table (or (%policy-table path)
                               (alexandria:copy-hash-table (store-cache store))))
                    (value (funcall function table)))
               (when value
                 (%atomic-json-write
                  path (mapcar #'policy-to-alist (alexandria:hash-table-values table))))
               (setf (store-cache store) table)
               value))))
      (error (e)
        (error 'policy-store-error
               :store store
               :operation :save
               :reason (format nil "~A" e))))))

(defmethod get-policy ((store json-file-policy-store) policy-id)
  "Get a policy from the JSON file store.

   Args:
     store: json-file-policy-store instance
     policy-id: Policy identifier

   Returns:
     policy struct or NIL if not found"
  (gethash policy-id (store-cache store)))

(defmethod set-policy ((store json-file-policy-store) policy)
  "Set a policy in the JSON file store.

   Args:
     store: json-file-policy-store instance
     policy: policy struct

   Returns:
     The policy-id"
  (%update-policies store
                    (lambda (table)
                      ;; Under the lock: two threads must not both make an ID.
                      (unless (policy-policy-id policy)
                        (setf (policy-policy-id policy)
                              (format nil "policy-~A-~A" (get-universal-time)
                                      (random 1000000))))
                      (setf (policy-updated-at policy) (get-universal-time))
                      (setf (gethash (policy-policy-id policy) table) policy)
                      (policy-policy-id policy))))

(defmethod delete-policy ((store json-file-policy-store) policy-id)
  "Delete a policy from the JSON file store.

   Args:
     store: json-file-policy-store instance
     policy-id: Policy identifier

   Returns:
     T if deleted, NIL if not found"
  (%update-policies store (lambda (table) (remhash policy-id table))))

(defmethod list-policies ((store json-file-policy-store) &key (enabled-only nil))
  "List all policies in the JSON file store.

   Args:
     store: json-file-policy-store instance
     enabled-only: If T, only return enabled policies

   Returns:
     List of policy structs"
  (let ((results nil))
    (maphash (lambda (id policy)
               (declare (ignore id))
               (when (or (not enabled-only) (policy-enabled policy))
                 (push policy results)))
             (store-cache store))
    results))

;;; Utility Functions

(defun make-in-memory-policy-store ()
  "Create an in-memory policy store.

   Returns:
     in-memory-policy-store instance"
  (make-instance 'in-memory-policy-store))

(defun make-json-file-policy-store (&optional (file-path nil))
  "Create a JSON file policy store.

   Args:
     file-path: Optional path to policy file (defaults to ~/.sw4rm/policies.json)

   Returns:
     json-file-policy-store instance"
  (if file-path
      (make-instance 'json-file-policy-store :file-path file-path)
      (make-instance 'json-file-policy-store)))

(defun create-policy (&key policy-id name description rules (enabled t) metadata)
  "Create a policy struct.

   Args:
     policy-id: Optional policy ID (generated if not provided)
     name: Policy name
     description: Policy description
     rules: List of rules (format depends on policy type)
     enabled: Whether policy is enabled (default T)
     metadata: Optional metadata plist

   Returns:
     policy struct"
  (make-policy
   :policy-id (or policy-id
                 (format nil "policy-~A-~A" (get-universal-time) (random 1000000)))
   :name name
   :description description
   :rules rules
   :enabled (and enabled t)
   :metadata metadata))
