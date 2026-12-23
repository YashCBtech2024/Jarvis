# The obvious guess at this file's contents is wrong in three ways: the
# greeting is spelled differently, it is built by concatenation rather than an
# f-string, and there is a second one further down. An edit written without
# reading the file will not match.
def greet(name):
    msg = "Hel" + "lo, " + name + "!"
    return msg


def greet_formally(name, title):
    return "Hello " + title + " " + name + ", welcome."
