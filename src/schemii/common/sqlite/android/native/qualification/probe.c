/* Host qualification only. This program and its control hooks never ship. */
#include <Python.h>
#include "binding.h"

PyMODINIT_FUNC PyInit__schemii_vfs(void);

static PyObject *start(PyObject *self, PyObject *arg) {
    (void)self;
    int fd = PyObject_AsFileDescriptor(arg);
    if (fd < 0)
        return NULL;
    sqlite3_vfs *prior = sqlite3_vfs_find(NULL);
    if (schemii_vfs_register_v1(fd, NULL) != SQLITE_CANTOPEN ||
        schemii_vfs_register_v1(fd, sqlite3_vfs_register) != SQLITE_OK ||
        schemii_vfs_register_v1(fd, sqlite3_vfs_register) != SQLITE_BUSY ||
        prior != sqlite3_vfs_find(NULL))
        return PyErr_Format(PyExc_RuntimeError, "registration failed");
    Py_RETURN_NONE;
}

static PyObject *counts(PyObject *self, PyObject *arg) {
    (void)self;
    (void)arg;
    scratch_counts c;
    if (scratch_counts_v1(&c) != SQLITE_OK)
        return PyErr_Format(PyExc_RuntimeError, "no pool");
    return Py_BuildValue("(iiiiiii)", c.assigned, c.reserved, c.files, c.handles, c.operations,
                         c.peak, c.denied);
}

static PyObject *stop(PyObject *self, PyObject *args) {
    (void)self;
    (void)args;
    return PyLong_FromLong(schemii_vfs_stop_v1());
}

static PyMethodDef methods[] = {{"start", start, METH_O, NULL},
                                {"counts", counts, METH_NOARGS, NULL},
                                {"stop", stop, METH_NOARGS, NULL},
                                {NULL, NULL, 0, NULL}};
static struct PyModuleDef module = {PyModuleDef_HEAD_INIT, .m_name = "_qualification", .m_size = -1,
                                    .m_methods = methods};
static PyObject *fixture(void) { return PyModule_Create(&module); }

int main(int argc, char **argv) {
    if (PyImport_AppendInittab("_schemii_vfs", PyInit__schemii_vfs) ||
        PyImport_AppendInittab("_qualification", fixture))
        return 2;
    return Py_BytesMain(argc, argv);
}
