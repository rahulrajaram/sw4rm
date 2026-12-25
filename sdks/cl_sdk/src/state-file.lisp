;;;; state-file.lisp
;;;; JSON state files: text encoding, private atomic writes and file locks
;;;;
;;;; The persistence backend, the secret store, the policy store and the
;;;; activity log share this file. The format is that of 0.6.0, a JSON array.

(in-package :sw4rm-sdk)

#+sbcl
(eval-when (:compile-toplevel :load-toplevel :execute)
  (require :sb-posix))

(define-condition state-file-error (error)
  ((path :initarg :path :reader state-file-error-path)
   (reason :initarg :reason :reader state-file-error-reason))
  (:report (lambda (condition stream)
             (format stream "~A: ~A"
                     (state-file-error-path condition)
                     (state-file-error-reason condition))))
  (:documentation "Signaled when a state file cannot be read, locked or written."))

(defun %state-file-error (path control &rest arguments)
  (error 'state-file-error
         :path (if (pathnamep path) (namestring path) path)
         :reason (apply #'format nil control arguments)))

;;; Text
;;;
;;; cl-json writes a character above U+FFFF as \u and five hex digits. JSON
;;; reads that as another character and a digit. Such characters are therefore
;;; given to cl-json as surrogate pairs. In addition, a hex digit after an
;;; escape is escaped too, so that a new file never contains the ambiguous
;;; sequence that SDK 0.6.0 wrote.

(defun %split-surrogates (string)
  "Return STRING with each character above U+FFFF as a surrogate pair."
  (if (every (lambda (char) (< (char-code char) #x10000)) string)
      string
      (with-output-to-string (out)
        (loop for char across string
              for code = (char-code char)
              do (if (< code #x10000)
                     (write-char char out)
                     (multiple-value-bind (high low) (floor (- code #x10000) #x400)
                       (write-char (code-char (+ #xD800 high)) out)
                       (write-char (code-char (+ #xDC00 low)) out)))))))

(defun %join-surrogates (string)
  "Return STRING with each surrogate pair as one character."
  (if (notany (lambda (char) (<= #xD800 (char-code char) #xDBFF)) string)
      string
      (with-output-to-string (out)
        (loop with index = 0
              while (< index (length string))
              do (let ((high (char-code (char string index)))
                       (low (if (< (1+ index) (length string))
                                (char-code (char string (1+ index)))
                                0)))
                   (cond ((and (<= #xD800 high #xDBFF) (<= #xDC00 low #xDFFF))
                          (write-char (code-char (+ #x10000
                                                    (* #x400 (- high #xD800))
                                                    (- low #xDC00)))
                                      out)
                          (incf index 2))
                         (t (write-char (char string index) out)
                            (incf index))))))))

(defun %plain-object-p (object)
  "Return true if OBJECT is written slot by slot: cl-json has no method of its own for it."
  #+sbcl
  (or (and (typep object 'structure-object)
           ;; cl-json cannot write a structure. Leave out those of SBCL itself.
           (not (sb-ext:package-locked-p (symbol-package (class-name (class-of object))))))
      (and (typep object 'standard-object)
           (eq (find-class 'standard-object)
               (first (sb-mop:method-specializers
                       (first (compute-applicable-methods #'json:encode-json (list object))))))))
  #-sbcl
  (progn object nil))

(defun %object-slots (object)
  "Return the bound slots of OBJECT as a hash table from slot name to value."
  (let ((slots (make-hash-table :test 'equal)))
    #+sbcl
    (dolist (slot (sb-mop:class-slots (class-of object)) slots)
      (let ((name (sb-mop:slot-definition-name slot)))
        (when (slot-boundp object name)
          (setf (gethash name slots) (slot-value object name)))))
    #-sbcl
    (progn object slots)))

(defun %map-json-strings (function value)
  "Return a copy of the JSON-encodable VALUE with FUNCTION applied to its strings."
  (labels ((walk (value)
             (typecase value
               (null nil)
               (string (funcall function value))
               (character (if (< (char-code value) #x10000)
                              value
                              (funcall function (string value))))
               (symbol
                (if (every (lambda (char) (< (char-code char) #x10000))
                           (symbol-name value))
                    value
                    (funcall function (funcall json:*lisp-identifier-name-to-json*
                                               (symbol-name value)))))
               (cons
                (let* ((head (list (walk (car value)))) (tail head))
                  (loop for rest = (cdr value) then (cdr rest)
                        while (consp rest)
                        do (setf tail (setf (cdr tail) (list (walk (car rest)))))
                        finally (setf (cdr tail) (walk rest)))
                  head))
               (vector (map 'vector #'walk value))
               (hash-table
                (let ((copy (make-hash-table :test 'equal)))
                  (maphash (lambda (key item) (setf (gethash (walk key) copy) (walk item)))
                           value)
                  copy))
               (t (if (%plain-object-p value)
                      (walk (%object-slots value))
                      value)))))
    (walk value)))

(defun %hex-code (text start end)
  "Return the number that the hex digits in TEXT from START to END give, or NIL."
  (and (<= end (length text))
       (loop for index from start below end always (digit-char-p (char text index) 16))
       (parse-integer text :start start :end end :radix 16)))

(defun %encode-json-text (value)
  "Return VALUE as unambiguous ASCII JSON text."
  (let ((text (json:encode-json-to-string
               (%map-json-strings #'%split-surrogates value))))
    (with-output-to-string (out)
      (loop with index = 0
            while (< index (length text))
            do (let ((char (char text index)))
                 (cond ((char/= char #\\)
                        (write-char char out)
                        (incf index))
                       ((char/= (char text (1+ index)) #\u)
                        (write-string text out :start index :end (+ index 2))
                        (incf index 2))
                       (t
                        (write-string text out :start index :end (+ index 6))
                        (incf index 6)
                        (when (%hex-code text index (1+ index))
                          (format out "\\u~4,'0X" (char-code (char text index)))
                          (incf index)))))))))

(defvar *ambiguous-escapes* :refuse
  "How to read text that SDK 0.6.0 may have damaged.

0.6.0 wrote U+1F600 as \\u1f600, which JSON reads as U+1F60 and the digit 0.
A file cannot say which one was meant. The default, :REFUSE, signals an error
and leaves the file alone. Bind this to :SUPPLEMENTARY to read such text as the
one character (an emoji, for example), or to :STANDARD to read it as plain JSON.
Files that 0.7.0 writes are never ambiguous.")

(defun %unicode-category (code)
  #+sbcl (sb-unicode:general-category (code-char code))
  #-sbcl (progn code :unknown))

(defun %classify-escape (code supplementary)
  "Say how to read an escape for CODE that is followed by more hex digits.
SUPPLEMENTARY is the code when the digits belong to it. Unassigned characters
rule one reading out."
  (let ((standard-category (%unicode-category code))
        (category (%unicode-category supplementary)))
    (cond ((eq category :cn) :standard)
          ((eq standard-category :cn) :supplementary)
          ((and (eq category :co) (not (eq standard-category :co))) :standard)
          (t :ambiguous))))

(defun %resolve-legacy-escapes (text path)
  "Return TEXT with each five or six digit escape of SDK 0.6.0 made standard.
Signal STATE-FILE-ERROR for an ambiguous one, unless *AMBIGUOUS-ESCAPES* decides."
  (with-output-to-string (out)
    (loop with index = 0
          with end = (length text)
          while (< index end)
          do (let* ((escape-p (and (char= (char text index) #\\) (< (1+ index) end)))
                    (code (and escape-p (char= (char text (1+ index)) #\u)
                               (%hex-code text (+ index 2) (+ index 6))))
                    (digits (cond ((or (null code) (< code #x1000)) 0)
                                  ((and (= code #x10FF) (%hex-code text (+ index 6) (+ index 8))) 2)
                                  ((%hex-code text (+ index 6) (+ index 7)) 1)
                                  (t 0)))
                    (supplementary (and (plusp digits)
                                        (%hex-code text (+ index 2) (+ index 6 digits))))
                    (reading (if supplementary (%classify-escape code supplementary) :standard)))
               (when (eq reading :ambiguous)
                 (setf reading *ambiguous-escapes*)
                 (unless (member reading '(:standard :supplementary))
                   (%state-file-error
                    path "The text \"~A\" at character ~D can mean U+~X, which SDK 0.6.0 ~
wrote incorrectly, or U+~X followed by \"~A\". The file was not changed. Bind ~
SW4RM-SDK::*AMBIGUOUS-ESCAPES* to :SUPPLEMENTARY or :STANDARD to choose"
                    (subseq text index (+ index 6 digits)) index supplementary code
                    (subseq text (+ index 6) (+ index 6 digits)))))
               (cond ((and supplementary (eq reading :supplementary))
                      (warn "~A: read ~A as the character U+~X, which SDK 0.6.0 wrote incorrectly"
                            path (subseq text index (+ index 6 digits)) supplementary)
                      (loop for half across (%split-surrogates (string (code-char supplementary)))
                            do (format out "\\u~4,'0X" (char-code half)))
                      (incf index (+ 6 digits)))
                     (t
                      (let ((next (+ index (cond (code 6) (escape-p 2) (t 1)))))
                        (write-string text out :start index :end next)
                        (setf index next))))))))

(defun %read-state-file (path)
  "Return the JSON array in the file at PATH as a list. NIL if it does not exist.
Anything else in the file is an error, so that a damaged file, or one of a newer
format, is never taken for an empty one."
  (when (probe-file path)
    (handler-case
        (let* ((text (with-open-file (stream path :external-format :utf-8)
                       (with-output-to-string (out)
                         (loop for char = (read-char stream nil) while char
                               do (write-char char out)))))
               (start (position-if-not (lambda (char)
                                         (find char '(#\Space #\Tab #\Newline #\Return)))
                                       text)))
          (unless start
            (%state-file-error path "The file is empty"))
          ;; 0.6.0 wrote an empty list as null.
          (unless (find (char text start) "[n")
            (%state-file-error path "Expected a JSON array. The file is damaged or ~
was written by a newer version"))
          (with-input-from-string (stream (%resolve-legacy-escapes text (namestring path)))
            (let ((value (json:decode-json stream)))
              (when (peek-char t stream nil)
                (%state-file-error path "Unexpected text after the JSON array"))
              (%map-json-strings #'%join-surrogates value))))
      (state-file-error (e) (error e))
      (error (e)
        ;; Do not quote the content: it may be secret.
        (%state-file-error path "Damaged JSON (~(~A~))" (type-of e))))))

;;; Names

(defun %encode-file-name (name)
  "Encode NAME for use as one file name. Different names give different results."
  (with-output-to-string (out)
    (loop for octet across (babel:string-to-octets name :encoding :utf-8)
          for char = (code-char octet)
          do (if (or (char<= #\a char #\z) (char<= #\A char #\Z) (char<= #\0 char #\9)
                     (find char "-_."))
                 (write-char char out)
                 (format out "%~2,'0X" octet)))))

(defun %decode-file-name (name)
  "Undo %ENCODE-FILE-NAME. Return NAME itself if it is not an encoded name."
  (or (ignore-errors
       (let ((octets (make-array (length name) :element-type '(unsigned-byte 8)
                                               :fill-pointer 0)))
         (loop with index = 0
               while (< index (length name))
               do (cond ((char= (char name index) #\%)
                         (vector-push (%hex-code name (+ index 1) (+ index 3)) octets)
                         (incf index 3))
                        (t (vector-push (char-code (char name index)) octets)
                           (incf index))))
         (let ((decoded (babel:octets-to-string octets :encoding :utf-8)))
           (and (string= (%encode-file-name decoded) name) decoded))))
      name))

;;; Files

(defun %sync-output-stream (stream)
  "Flush STREAM to the operating system, including its file descriptor on SBCL.

The SBCL path provides the same file durability guarantee as the Python and
Elixir backends. Other implementations still get a flushed stream and retain
the atomic rename guarantee, but cannot claim power-loss durability without a
portable fsync API."
  (force-output stream)
  #+sbcl
  (sb-posix:fsync (sb-sys:fd-stream-fd stream))
  #-sbcl
  t)

(defun %sync-directory (directory)
  "Sync DIRECTORY after a rename when the host exposes POSIX fsync."
  #+sbcl
  (let ((fd (sb-posix:open (namestring directory) sb-posix:o-rdonly)))
    (unwind-protect
         (sb-posix:fsync fd)
      (sb-posix:close fd)))
  #-sbcl
  (declare (ignore directory)))

#+sbcl
(defun %file-mode (file)
  "Return the permission bits of FILE, a native name or a file descriptor."
  (logand #o7777 (sb-posix:stat-mode (if (integerp file)
                                         (sb-posix:fstat file)
                                         (sb-posix:stat file)))))

(defun %create-private-file (path &key mode (strict t))
  "Create PATH, readable and writable only by its owner, and return its stream.
If MODE is given, the still empty file is then changed to MODE.
Return NIL if PATH exists. If STRICT, signal an error if the mode cannot be
guaranteed."
  #+sbcl
  (let ((name (sb-ext:native-namestring (merge-pathnames path)))
        (stream nil))
    (let ((fd (handler-case
                  (sb-posix:open name (logior sb-posix:o-wronly sb-posix:o-creat
                                              sb-posix:o-excl)
                                 #o600)
                (sb-posix:syscall-error (e)
                  (if (= (sb-posix:syscall-errno e) sb-posix:eexist)
                      (return-from %create-private-file nil)
                      (error e))))))
      (unwind-protect
           (progn
             (cond (mode
                    (unless (= mode (%file-mode fd))
                      (sb-posix:fchmod fd mode)))
                   ;; Some filesystems accept a mode and ignore it.
                   ((and strict (plusp (logand #o077 (%file-mode fd))))
                    (error "The filesystem does not keep ~A private to its owner" name)))
             (setf stream (sb-sys:make-fd-stream fd :output t :buffering :full
                                                    :external-format :utf-8
                                                    :file name)))
        (unless stream
          (sb-posix:close fd)
          (sb-posix:unlink name)))))
  #-sbcl
  (declare (ignore mode))
  #-sbcl
  (if strict
      (error "Cannot create ~A with private permissions on ~A"
             path (lisp-implementation-type))
      (open path :direction :output :if-exists nil :if-does-not-exist :create)))

(defun %open-temporary-sibling (path private)
  "Create a new file with a unique name next to PATH. Return its stream and path.
It is private to its owner, but unless PRIVATE it has the permissions of an
existing PATH (on SBCL)."
  (let* ((target (probe-file path))
         (mode #+sbcl (and target (not private)
                           (%file-mode (sb-ext:native-namestring target)))
               #-sbcl (progn target nil)))
    (loop
      (let* ((name (format nil ".~A-~A" (pathname-name path) (uuid:make-v4-uuid)))
             (tmp (merge-pathnames (make-pathname :name name :type "tmp") path))
             (stream (%create-private-file tmp :mode mode :strict private)))
        (when stream
          (return (values stream tmp)))))))

(defun %delete-stale-siblings (path)
  "Delete temporary files that killed writers of PATH left. The caller holds its lock."
  (let ((prefix (format nil ".~A-" (pathname-name path))))
    (dolist (file (uiop:directory-files
                   (uiop:pathname-directory-pathname (merge-pathnames path))))
      (let ((name (pathname-name file)))
        (when (and (equal (pathname-type file) "tmp")
                   (stringp name)
                   (= (length name) (+ (length prefix) 36))
                   (string= prefix name :end2 (length prefix))
                   (cl-ppcre:scan "^[0-9A-Fa-f-]{36}$" name :start (length prefix)))
          (ignore-errors (delete-file file)))))))

(defun %atomic-json-write (path records &key private)
  "Write the list RECORDS through a synced sibling and atomic rename.

Each call has its own sibling, so writers in other processes cannot mix their
output with this one; the last rename wins. A new file has mode 0600. If
PRIVATE, the write fails if that is not possible."
  ;; Encode first: a value that JSON cannot hold must not touch the disk.
  (let ((text (if records (%encode-json-text records) "[]")))
    (multiple-value-bind (stream tmp) (%open-temporary-sibling path private)
      (let ((renamed nil))
        (unwind-protect
             (progn
               (with-open-stream (stream stream)
                 (write-string text stream)
                 (%sync-output-stream stream))
               ;; RENAME-FILE would give a target without a type the type "tmp".
               (rename-file tmp (make-pathname :type (or (pathname-type path) :unspecific)
                                               :defaults path))
               (setf renamed t))
          (unless renamed
            (uiop:delete-file-if-exists tmp)))))
    (%sync-directory (make-pathname :name nil :type nil
                                    :defaults (merge-pathnames path)))
    t))

;;; Locks
;;;
;;; An flock on a separate, empty file: the state file itself is replaced on
;;; every write. The operating system drops the lock when the process ends.

(defun %lock-path (path)
  "Return the native name of the lock file for PATH."
  (let ((path (merge-pathnames path)))
    (ensure-directories-exist path)
    (uiop:native-namestring
     (merge-pathnames (make-pathname :name (format nil ".~A" (file-namestring path))
                                     :type "lock")
                      path))))

(defun %try-lock (lock-path)
  "Lock the file LOCK-PATH. Return its descriptor, or NIL if it is locked elsewhere."
  #+sbcl
  (let ((fd (sb-posix:open lock-path (logior sb-posix:o-rdwr sb-posix:o-creat) #o600))
        (locked nil))
    (unwind-protect
         (progn
           (sb-posix:fcntl fd sb-posix:f-setfd 1) ; FD_CLOEXEC
           (setf locked (zerop (cffi:foreign-funcall "flock" :int fd :int 6 :int)))
           (unless locked
             (let ((errno (sb-alien:get-errno)))
               (unless (member errno (list sb-posix:eagain sb-posix:eintr))
                 (%state-file-error lock-path "Cannot lock: ~A" (sb-int:strerror errno)))))
           (and locked fd))
      (unless locked (sb-posix:close fd))))
  #-sbcl
  (progn lock-path :unsupported))

(defun %unlock (fd)
  #+sbcl (sb-posix:close fd)
  #-sbcl fd)

(defun %call-with-state-file-lock (path function &key (timeout 30))
  "Call FUNCTION while no other process or thread holds the lock for PATH.
Signal STATE-FILE-ERROR if the lock is not free within TIMEOUT seconds."
  (let* ((lock-path (%lock-path path))
         (deadline (+ (get-internal-real-time) (* timeout internal-time-units-per-second)))
         (fd (loop
               (let ((fd (%try-lock lock-path)))
                 (when fd (return fd))
                 (when (> (get-internal-real-time) deadline)
                   (%state-file-error path "Another process has held ~A for ~D seconds"
                                      lock-path timeout))
                 (sleep 0.02)))))
    (unwind-protect
         (progn (%delete-stale-siblings path)
                (funcall function))
      (%unlock fd))))

(defvar *owned-state-files* (make-hash-table :test 'equal)
  "Lock file name to descriptor, for the files that this process owns.")

(defvar *owned-state-files-lock* (bt:make-lock "sw4rm-owned-state-files"))

(uiop:register-image-dump-hook (lambda () (clrhash *owned-state-files*)) nil)

(defun %own-state-file (path)
  "Make this process the only writer of PATH until it ends or releases PATH."
  (let ((lock-path (%lock-path path)))
    (bt:with-lock-held (*owned-state-files-lock*)
      (or (gethash lock-path *owned-state-files*)
          (let ((fd (%try-lock lock-path)))
            (unless fd
              (%state-file-error path "Another process is writing this file. ~
Give each process its own directory or namespace"))
            (%delete-stale-siblings path)
            (setf (gethash lock-path *owned-state-files*) fd))))))

(defun %disown-state-files (directory)
  "Release the files in DIRECTORY that this process owns."
  (let ((directory (uiop:native-namestring (uiop:ensure-directory-pathname
                                            (merge-pathnames directory)))))
    (bt:with-lock-held (*owned-state-files-lock*)
      (loop for lock-path being the hash-keys of *owned-state-files* using (hash-value fd)
            when (uiop:string-prefix-p directory lock-path)
              collect lock-path into released
              and do (%unlock fd)
            finally (dolist (lock-path released)
                      (remhash lock-path *owned-state-files*))))))
