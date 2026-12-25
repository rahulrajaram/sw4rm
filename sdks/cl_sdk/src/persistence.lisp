;;;; persistence.lisp
;;;; Persistence backends for SW4RM SDK

(in-package :sw4rm-sdk)

;;; Condition Types

(define-condition persistence-error (error)
  ((backend :initarg :backend :reader backend)
   (operation :initarg :operation :reader operation)
   (reason :initarg :reason :reader reason))
  (:report (lambda (condition stream)
             (format stream "Persistence error in ~A during ~A: ~A"
                     (backend condition)
                     (operation condition)
                     (reason condition))))
  (:documentation "Signaled when a persistence operation fails."))

;;; Persistence Backend Protocol

(defgeneric save-records (backend records &key namespace)
  (:documentation "Save records to persistent storage.

   Args:
     backend: Persistence backend instance
     records: List of records to save
     namespace: Optional namespace/collection name

   Returns:
     Number of records saved"))

(defgeneric load-records (backend &key namespace)
  (:documentation "Load records from persistent storage.

   Args:
     backend: Persistence backend instance
     namespace: Optional namespace/collection name

   Returns:
     List of records"))

;;; clear-records generic defined in audit.lisp (loaded earlier)

;;; JSON File Persistence Backend

(defclass json-file-persistence ()
  ((base-directory
    :initarg :base-directory
    :accessor base-directory
    :type pathname
    :initform (merge-pathnames ".sw4rm/" (user-homedir-pathname))
    :documentation "Base directory for persistence files.")

   (lock
    :accessor persistence-lock
    :initform (bt:make-lock "json-persistence-lock")
    :documentation "Lock for thread-safe operations."))
  (:documentation "JSON file-based persistence backend.
                   Stores records as JSON files in a directory structure."))

(defmethod initialize-instance :after ((backend json-file-persistence) &key)
  "Ensure base directory exists."
  (ensure-directories-exist (base-directory backend)))

(defun get-namespace-path (backend namespace)
  "Get the file path for a namespace.

   The name is encoded, so the file is always in the base directory. A file that
   SDK 0.6.0 made in or below that directory under the plain name stays in use,
   unless its name is also the encoded name of another namespace.

   Args:
     backend: json-file-persistence instance
     namespace: Namespace name (string)

   Returns:
     Pathname for the namespace file

   Signals:
     VALIDATION-ERROR: If the name is empty, too long or has control characters
     PERSISTENCE-ERROR: If the only file for it can belong to another namespace"
  (let ((name (or namespace "default")))
    (unless (and (stringp name) (plusp (length name))
                 (notany (lambda (char) (< (char-code char) 32)) name)
                 (<= (length (%encode-file-name name)) 200))
      (error 'validation-error
             :message "Invalid namespace"
             :field "namespace"
             :constraint "1 to 200 bytes after encoding, no control characters"))
    (let ((encoded (uiop:parse-native-namestring
                    (format nil "~A~A.json"
                            (uiop:native-namestring (base-directory backend))
                            (%encode-file-name name)))))
      (if (string= name (%encode-file-name name))
          encoded
          (let ((legacy (and (not (probe-file encoded))
                             (%legacy-namespace-path backend name))))
            (when legacy
              (%check-legacy-owner backend name legacy encoded))
            (or legacy encoded))))))

(defun %check-legacy-owner (backend name legacy encoded)
  "Signal an error if the file LEGACY of NAME is also the encoded file of another namespace."
  (let* ((stem (pathname-name legacy))
         (owner (%decode-file-name stem)))
    (when (and (string/= owner name)
               (string= (%encode-file-name owner) stem)
               (equal (probe-file (uiop:pathname-directory-pathname legacy))
                      (probe-file (base-directory backend))))
      (error 'persistence-error
             :backend backend
             :operation :find-file
             :reason (format nil "The file ~A can belong to namespace ~S (SDK 0.6.0) or ~S. ~
It was not changed. If it belongs to ~S, rename it to ~A. If it belongs to ~S, it has the ~
right name: to use ~S too, create ~A with the text []"
                             (uiop:native-namestring legacy) name owner
                             name (uiop:native-namestring encoded) owner
                             name (uiop:native-namestring encoded))))))

(defun %legacy-namespace-path (backend name)
  "Return the file that SDK 0.6.0 used for NAME if it exists below the base directory."
  (ignore-errors
   (let ((relative (parse-namestring (format nil "~A.json" name))))
     (when (and (not (wild-pathname-p relative))
                (or (null (pathname-directory relative))
                    (and (eq (first (pathname-directory relative)) :relative)
                         (every #'stringp (rest (pathname-directory relative))))))
       (let ((path (merge-pathnames relative (base-directory backend))))
         (and (probe-file path) path))))))

(defun close-persistence (backend)
  "Let other processes write the files of BACKEND, a json-file-persistence instance.

   The first save to a namespace makes this process its only writer. Without this
   call that lasts until the process ends."
  (%disown-state-files (base-directory backend))
  backend)

(defun %plist-record-p (record)
  "Return true if RECORD is a plist with keyword keys."
  (and (consp record)
       (null (cdr (last record)))
       (evenp (length record))
       (loop for key in record by #'cddr always (keywordp key))))

(defun %record-for-json (record)
  "Return RECORD in the form that is written as a JSON object."
  (if (%plist-record-p record)
      (loop for (key value) on record by #'cddr collect (cons key value))
      record))

(defmethod save-records ((backend json-file-persistence) records &key (namespace nil))
  "Save records to a JSON file.

   One process can write a namespace. The first save claims it, and a save from
   another process is refused. See CLOSE-PERSISTENCE. A new file has mode 0600.

   Args:
     backend: json-file-persistence instance
     records: List of records (plists with keyword keys, alists, hash tables or,
       on SBCL, structures such as activity entries), each stored as a JSON object. LOAD-RECORDS returns them as alists.
     namespace: Optional namespace (default 'default')

   Returns:
     Number of records saved

   Signals:
     PERSISTENCE-ERROR: If save fails"
  (bt:with-lock-held ((persistence-lock backend))
    (let ((file-path (get-namespace-path backend namespace)))
      (handler-case
          (progn
            (%own-state-file file-path)
            (%atomic-json-write file-path (mapcar #'%record-for-json records))
            (length records))
        (error (e)
          (error 'persistence-error
                 :backend backend
                 :operation :save
                 :reason (format nil "~A" e)))))))

(defmethod load-records ((backend json-file-persistence) &key (namespace nil))
  "Load records from a JSON file.

   Args:
     backend: json-file-persistence instance
     namespace: Optional namespace (default 'default')

   Returns:
     List of records. A record saved as a plist, alist or hash table is an alist
     with keyword keys. NIL if the namespace does not exist.

   Signals:
     PERSISTENCE-ERROR: If the file is damaged. It is left as it is."
  (bt:with-lock-held ((persistence-lock backend))
    (let ((file-path (get-namespace-path backend namespace)))
      (if (probe-file file-path)
          (handler-case
              (%read-state-file file-path)
            (error (e)
              (error 'persistence-error
                     :backend backend
                     :operation :load
                     :reason (format nil "~A" e))))
          nil))))

(defmethod clear-records ((backend json-file-persistence) &key (namespace nil))
  "Clear all records in a namespace.

   Args:
     backend: json-file-persistence instance
     namespace: Optional namespace (default 'default')

   Returns:
     Number of records deleted"
  (bt:with-lock-held ((persistence-lock backend))
    (let* ((file-path (get-namespace-path backend namespace))
           (count 0))
      (when (probe-file file-path)
        (handler-case
            (progn
              (%own-state-file file-path)
              (setf count (length (%read-state-file file-path)))
              ;; Delete file
              (delete-file file-path))
          (error (e)
            (error 'persistence-error
                   :backend backend
                   :operation :clear
                   :reason (format nil "~A" e)))))
      count)))

(defmethod list-namespaces ((backend json-file-persistence))
  "List all namespaces (files) in the persistence backend.

   A file is listed under the namespace that LOAD-RECORDS reads it for. SDK 0.6.0 may
   have made a file such as a%2Fb.json, listed as \"a/b\", for the namespace \"a%2Fb\".

   Args:
     backend: json-file-persistence instance

   Returns:
     List of namespace names (strings)"
  (let ((namespaces nil))
    (dolist (path (uiop:directory-files (base-directory backend)))
      (when (equal (pathname-type path) "json")
        (push (%decode-file-name (pathname-name path)) namespaces)))
    namespaces))

;;; In-Memory Persistence Backend (for testing)

(defclass in-memory-persistence ()
  ((storage
    :accessor persistence-storage
    :type hash-table
    :initform (make-hash-table :test 'equal)
    :documentation "Hash table mapping namespaces to record lists.")

   (lock
    :accessor persistence-lock
    :initform (bt:make-lock "memory-persistence-lock")
    :documentation "Lock for thread-safe operations."))
  (:documentation "In-memory persistence backend for testing.
                   Records are stored in memory only and lost on restart."))

(defmethod save-records ((backend in-memory-persistence) records &key (namespace nil))
  "Save records to memory.

   Args:
     backend: in-memory-persistence instance
     records: List of records
     namespace: Optional namespace (default 'default')

   Returns:
     Number of records saved"
  (bt:with-lock-held ((persistence-lock backend))
    (let ((ns (or namespace "default")))
      (setf (gethash ns (persistence-storage backend)) (copy-list records))
      (length records))))

(defmethod load-records ((backend in-memory-persistence) &key (namespace nil))
  "Load records from memory.

   Args:
     backend: in-memory-persistence instance
     namespace: Optional namespace (default 'default')

   Returns:
     List of records"
  (bt:with-lock-held ((persistence-lock backend))
    (let ((ns (or namespace "default")))
      (gethash ns (persistence-storage backend)))))

(defmethod clear-records ((backend in-memory-persistence) &key (namespace nil))
  "Clear records from memory.

   Args:
     backend: in-memory-persistence instance
     namespace: Optional namespace (default 'default')

   Returns:
     Number of records deleted"
  (bt:with-lock-held ((persistence-lock backend))
    (let* ((ns (or namespace "default"))
           (records (gethash ns (persistence-storage backend)))
           (count (length records)))
      (remhash ns (persistence-storage backend))
      count)))

(defmethod list-namespaces ((backend in-memory-persistence))
  "List all namespaces in the in-memory backend.

   Args:
     backend: in-memory-persistence instance

   Returns:
     List of namespace names (strings)"
  (let ((namespaces nil))
    (maphash (lambda (ns records)
               (declare (ignore records))
               (push ns namespaces))
             (persistence-storage backend))
    namespaces))

;;; Utility Functions

(defun make-json-file-persistence (&optional (base-directory nil))
  "Create a JSON file persistence backend.

   Args:
     base-directory: Optional base directory (defaults to ~/.sw4rm/)

   Returns:
     json-file-persistence instance"
  (if base-directory
      (make-instance 'json-file-persistence :base-directory base-directory)
      (make-instance 'json-file-persistence)))

(defun make-in-memory-persistence ()
  "Create an in-memory persistence backend.

   Returns:
     in-memory-persistence instance"
  (make-instance 'in-memory-persistence))

;;; Record Serialization Utilities

(defun serialize-record (record)
  "Convert a record to a JSON-serializable form.

   Args:
     record: Record (plist, hash table, or struct)

   Returns:
     Plist suitable for JSON encoding"
  (cond
    ((listp record)
     ;; Already a plist
     record)

    ((hash-table-p record)
     ;; Convert hash table to alist for JSON encoding
     (let ((result nil))
       (maphash (lambda (k v)
                  (push (cons k v) result))
                record)
       result))

    (t
     ;; For structs, use format and read back (simple but limited)
     (format nil "~S" record))))

(defun deserialize-record (data)
  "Convert JSON data back to a record.

   Args:
     data: Deserialized JSON data (alist or plist)

   Returns:
     Record in appropriate format"
  ;; JSON decode returns alists, convert to plist
  (if (and (consp data) (consp (car data)))
      ;; Alist format
      (loop for (key . value) in data
            append (list key value))
      ;; Already plist or other format
      data))
