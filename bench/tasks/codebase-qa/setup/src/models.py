from .validators import is_valid_email

class Contact:
    def __init__(self, name, email):
        if not is_valid_email(email):
            raise ValueError("bad email")
        self.name, self.email = name, email
