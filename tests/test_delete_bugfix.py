"""Test that the delete button bug fix works for tab-separated files."""
import os
import tempfile


def test_delete_works_for_tab_separated_notepad_file():
    """The bug: break was outside the if, so tab-separated lines were never matched.
    
    Before the fix, a line like "12345\t3420026566347011" would not match because:
    1. The loop checks comma first: "," not in line -> continue
    2. The break executes anyway (it was outside the if)
    3. Tab is never checked
    
    After the fix, the break only executes when a separator is found.
    """
    from main_web import Api
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False, 
                                      encoding='utf-8') as f:
        # Tab-separated notepad format (the seller's master list)
        f.write("12345\t3420026566347011\n")
        f.write("12346\t3420026566347012\n")
        f.write("12347\t3420026566347013\n")
        path = f.name
    
    try:
        # Delete the middle row
        removed = Api._delete_from_output(path, "12346", "3420026566347012")
        assert removed == 1, f"Expected 1 row removed, got {removed}"
        
        # Verify the file now has only 2 rows
        with open(path, 'r', encoding='utf-8') as f:
            lines = [line.strip() for line in f if line.strip()]
        
        assert len(lines) == 2, f"Expected 2 rows left, got {len(lines)}: {lines}"
        assert "12345\t3420026566347011" in lines[0]
        assert "12347\t3420026566347013" in lines[1]
        assert "12346" not in "\n".join(lines)
        
        print("✓ Tab-separated delete works correctly")
        
    finally:
        if os.path.exists(path):
            os.unlink(path)


def test_delete_works_for_comma_separated_file():
    """Verify comma-separated files still work (regression check)."""
    from main_web import Api
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False,
                                      encoding='utf-8') as f:
        # Comma-separated format
        f.write("12345,3420026566347011\n")
        f.write("12346,3420026566347012\n")
        f.write("12347,3420026566347013\n")
        path = f.name
    
    try:
        removed = Api._delete_from_output(path, "12346", "3420026566347012")
        assert removed == 1
        
        with open(path, 'r', encoding='utf-8') as f:
            lines = [line.strip() for line in f if line.strip()]
        
        assert len(lines) == 2
        assert "12346" not in "\n".join(lines)
        
        print("✓ Comma-separated delete works correctly")
        
    finally:
        if os.path.exists(path):
            os.unlink(path)


if __name__ == "__main__":
    test_delete_works_for_tab_separated_notepad_file()
    test_delete_works_for_comma_separated_file()
    print("\n✓ All delete bug fix tests passed!")
