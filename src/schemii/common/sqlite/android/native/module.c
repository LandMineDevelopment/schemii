#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include "binding.h"

static int token_arg(PyObject *arg, scratch_op *token) {
    if (!PyLong_CheckExact(arg)) {
        PyErr_SetString(PyExc_TypeError, "Invalid scratch token");
        return 0;
    }
    *token = PyLong_AsUnsignedLongLong(arg);
    return !PyErr_Occurred();
}

static PyObject *begin(PyObject *self, PyObject *arg) {
    (void)self;
    scratch_op token;
    if (!token_arg(arg, &token))
        return NULL;
    int rc = owner_begin(&token);
    if (rc == SQLITE_LOCKED)
        return PyErr_Format(PyExc_BlockingIOError, "Owner close in progress");
    if (rc != SQLITE_OK)
        return PyErr_Format(PyExc_RuntimeError, "Owner scope refused (%d)", rc);
    PyObject *result = PyLong_FromUnsignedLongLong(token);
    if (!result)
        owner_finish();
    return result;
}

static PyObject *bind_read(PyObject *self, PyObject *args) {
    (void)self;
    int dir, db;
    if (!PyArg_ParseTuple(args, "ii", &dir, &db))
        return NULL;
    return PyLong_FromLong(owner_bind(dir, db));
}

static PyObject *cancel(PyObject *self, PyObject *arg) {
    (void)self;
    scratch_op token;
    if (!token_arg(arg, &token))
        return NULL;
    return PyLong_FromLong(scratch_cancel_v1(token));
}

static PyObject *status(PyObject *self, PyObject *args) {
    (void)self;
    (void)args;
    return PyLong_FromLong(owner_status());
}

static PyObject *prepare_close(PyObject *self, PyObject *args) {
    (void)self;
    (void)args;
    return PyLong_FromLong(owner_prepare_close());
}

static PyObject *finish(PyObject *self, PyObject *args) {
    (void)self;
    (void)args;
    return PyLong_FromLong(owner_finish());
}

static PyObject *fence(PyObject *self, PyObject *args) {
    (void)self;
    (void)args;
    owner_fence();
    Py_RETURN_NONE;
}

static PyMethodDef methods[] = {{"begin", begin, METH_O, NULL},
                                {"bind_read", bind_read, METH_VARARGS, NULL},
                                {"cancel", cancel, METH_O, NULL},
                                {"status", status, METH_NOARGS, NULL},
                                {"prepare_close", prepare_close, METH_NOARGS, NULL},
                                {"finish", finish, METH_NOARGS, NULL},
                                {"fence", fence, METH_NOARGS, NULL},
                                {NULL, NULL, 0, NULL}};

static struct PyModuleDef module = {PyModuleDef_HEAD_INIT, .m_name = "_schemii_vfs", .m_size = -1,
                                    .m_methods = methods};

PyMODINIT_FUNC PyInit__schemii_vfs(void) { return PyModule_Create(&module); }
