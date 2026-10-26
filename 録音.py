"""Launch レコードApp. Business logic lives in the focused recorder modules."""
# Initialize the startup clock before loading GUI and audio dependencies.
import recorder_settings
from recorder_app import main

if __name__ == "__main__":
    main()
